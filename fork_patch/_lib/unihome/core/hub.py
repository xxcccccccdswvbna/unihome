from __future__ import annotations
from collections import OrderedDict
import asyncio
import contextlib
import dataclasses
import heapq
import logging
import math
import re
import sys
import time
import weakref
from collections.abc import Callable,Iterable,Iterator,Mapping,MutableMapping,Sequence,Set as AbstractSet
from dataclasses import dataclass,field
from types import MappingProxyType
from typing import TYPE_CHECKING,Any,Protocol
from unihome.core import bus as topics
from unihome.core.bus import EventBus
from unihome.core.device_classify import is_sleepy_device_info
from unihome.core.device_state import(DeviceAvailability,DeviceCapabilities,DeviceControlAuthority,DeviceIdentity)
from unihome.core.scale_s400 import(S400_EVENT_EIID,S400_EVENT_SIID,S400_VIRTUAL_SIID,decode_s400_packed,extract_s400_event_raw,is_s400_model)
from unihome.core.spec import _PLACEHOLDER_SPEC_PREFIXES,INT_FORMATS,DeviceSpec,SpecError,SpecLoader
from unihome.core.types import(CLIENT_FILLED_ORIGIN,SUPERSEDED_WRITE_ORIGIN,DEFAULT_PRIORITY,ActionCall,DeviceInfo,Event,PropKey,PropValue,TransportKind,is_write_ok)
from unihome.core.values import(SpecValueError,check_readable,check_writable,coerce_action_params,coerce_value,decode_value)
from unihome.transports.base import DEVICE_OFFLINE_CODES,DeviceOffline,TransportError
_LOG=logging.getLogger(__name__)
_UNRANKED=1000
_LAN_VERIFY_TIMEOUT_S=5.0
_LAN_VERIFY_REPROBE_DELAY_S=0.25
_MAINS_ACTUATOR_SERVICES=frozenset({"switch","light","outlet","curtain","fan","air-conditioner","thermostat","heater","humidifier","dehumidifier","air-purifier","airer","vacuum","water-heater","kettle","cooker","washer","dishwasher","oven","microwave","motor-controller","valve"})
def _is_battery_only_spec(spec):
 if spec is None:
  return False
 services=getattr(spec,"services",None)
 svc_names=({str(getattr(svc,"name","")or "").lower()for svc in services.values()}if isinstance(services,Mapping)else set())
 if svc_names&_MAINS_ACTUATOR_SERVICES:
  return False
 if "battery" in svc_names:
  return True
 iter_props=getattr(spec,"iter_props",None)
 if callable(iter_props):
  for p in iter_props():
   urn_name=str(getattr(getattr(p,"urn",None),"name","")or "").lower()
   p_name=str(getattr(p,"name","")or "").lower()
   if urn_name=="battery-level" or p_name=="battery-level":
    return True
 return False
_VIRTUAL_SENSOR_SIID=90
_VIRTUAL_PROP_NAMES={1:("temperature",),2:("relative-humidity","humidity"),3:("battery-level","battery"),4:("illumination","illuminance"),5:("contact-state","door-state","window-state"),6:("occupancy-status","motion-state","presence-status"),7:("no-one-duration","no-motion-duration"),8:("submersion-state","water-leak"),9:("smoke-status","smoke-concentration","status"),20:("near-occupancy","customized-property-1","customized-property-2"),21:("no-one-duration",),22:("has-someone-duration",),23:("occupancy-status",),24:("customized-property-1","customized-property-2"),25:("moisture","soil-moisture"),26:("conductivity","soil-conductivity"),27:("hcho-density","formaldehyde"),28:("co2-density",),29:("atmospheric-pressure",),30:("pm2.5-density",),31:("pm10-density",),32:("voltage",),33:("low-battery","battery-low"),34:("gas-concentration","gas-sensor-state"),35:("filter-left-level","brush-left-level"),36:("detection-distance","target-distance")}
_BLE_BUTTON_VIRTUAL_SIID=6
_BLE_BUTTON_VIRTUAL_EIID=1
_BLE_BUTTON_EVENT_NAMES={"single":("click","press","single-click"),"double":("double-click","double_click"),"long":("long-press","long_press"),"hold":("long-press","long_press","hold")}
_BLE_TO_VIRTUAL_PIID={(2,1):1,(2,2):2,(2,3):4,(3,1):3,(4,1):5,(4,2):6,(4,3):8,(4,4):9,(4,12):20,(5,1):7,(5,5):23,(5,10):21,(5,11):22,(5,12):24,(2,4):25,(2,5):26,(2,6):27,(2,8):28,(2,9):29,(2,10):30,(2,11):31,(3,2):32,(3,3):33,(4,5):34,(5,2):35,(5,6):36}
_BLE_VIRTUAL_ORIGIN="ble_virtual"
_UNSET=object()
def _is_ble_source(source):
 if source is TransportKind.BLE:
  return True
 if type(source)is str:
  return source=="ble"
 return source=="ble" or getattr(source,"value",None)=="ble" or str(source)=="ble"
def _is_ble_virtual_pv(pv):
 if pv.origin==_BLE_VIRTUAL_ORIGIN:
  return True
 src=pv.source
 return src is not None and(src is TransportKind.BLE or(type(src)is not TransportKind and _is_ble_source(src)))
_PLACEHOLDER_MODEL_PREFIXES=_PLACEHOLDER_SPEC_PREFIXES
_PLACEHOLDER_NAME_RE=re.compile(r"^(?:" r"(?:xiaomi[\s_.-]+)?(?:ble|mesh)[\s_.-]*(?:\d+|device)" r"|xiaomi\s+\d+\s*\([^)]+\)" r"|miot\s+ble/mesh\b.*" r"|xh_[0-9a-f]{8,}" r")$",re.IGNORECASE)
def is_placeholder_model(val):
 if not val:
  return True
 s=val.strip()
 if not s:
  return True
 low=s.lower()
 return low=="xiaomi.unknown" or low.startswith(_PLACEHOLDER_MODEL_PREFIXES)
def is_placeholder_name(val,*,did="",model=""):
 if not val:
  return True
 s=val.strip()
 if not s:
  return True
 if did and s==did:
  return True
 if model and s==model and is_placeholder_model(model):
  return True
 return bool(_PLACEHOLDER_NAME_RE.match(s))
class Router(Protocol):
 async def get_props(self,keys):...
 async def set_props(self,values):...
 async def call_action(self,call):...
def _decode_pv_with_spec(spec,key,pv,val):
 svc=spec.services.get(key.siid)
 p=svc.properties.get(key.piid)if svc is not None else None
 if p is None:
  return pv,val
 if p.transform:
  decoded=decode_value(p,val)
 else:
  fmt=p.format
  tv=type(val)
  if((tv is bool and fmt=="bool")or(tv is int and fmt in INT_FORMATS and-9007199254740992<val<9007199254740992)or(tv is float and fmt=="float" and math.isfinite(val))or(tv is str and fmt=="string")):
   decoded=val
  else:
   decoded=decode_value(p,val)
 if decoded is not val and(type(decoded)is not type(val)or decoded!=val):
  if type(pv)is PropValue:
   pv=PropValue(key=key,value=decoded,code=0,ts=pv.ts,source=pv.source,origin=pv.origin)
  else:
   pv=dataclasses.replace(pv,value=decoded)
  val=decoded
 return pv,val
_EMPTY_FROZENSET=frozenset()
@dataclass(slots=True)
class DeviceRecord:
 info:DeviceInfo
 sources:set[TransportKind]=field(default_factory=set)
 field_rank:dict[str,int]=field(default_factory=dict)
 availability:dict[Any,bool]=field(default_factory=dict)
 last_seen:float=field(default_factory=time.monotonic)
 identity:DeviceIdentity=field(init=False)
 capabilities:DeviceCapabilities=field(default_factory=DeviceCapabilities)
 availability_state:DeviceAvailability=field(init=False)
 control:DeviceControlAuthority=field(init=False)
 _sources_frozen:frozenset[TransportKind]|None=field(default=None,init=False,repr=False,compare=False)
 def __post_init__(self):
  self.identity=DeviceIdentity(did=self.info.did,name=self.info.name or "",model=self.info.model or "",urn=self.info.urn or "",mac=self.info.mac or "")
  self.availability_state=DeviceAvailability(by_source=self.availability,online=self.info.online,last_seen=self.last_seen)
  self.control=DeviceControlAuthority(transport_rank=self.field_rank)
def _rank(source):
 return DEFAULT_PRIORITY.get(source,_UNRANKED)if source is not None else _UNRANKED
def _unpack_prop_key(key):
 if isinstance(key,PropKey):
  return(key.did,key.siid,key.piid)
 if isinstance(key,tuple)and len(key)==3:
  return(str(key[0]),int(key[1]),int(key[2]))
 return None
class _HubStateView(MutableMapping[PropKey,PropValue]):
 __slots__=("_did_values",)
 def __init__(self,did_values):
  self._did_values=did_values
 def __getitem__(self,key):
  parts=_unpack_prop_key(key)
  if parts is None:
   raise KeyError(key)
  did,siid,piid=parts
  dmap=self._did_values.get(did)
  if dmap is None:
   raise KeyError(key)
  return dmap[(siid,piid)]
 def __setitem__(self,key,value):
  parts=_unpack_prop_key(key)
  if parts is None:
   raise TypeError(f"expected PropKey or (did, siid, piid) tuple, got {type(key).__name__}")
  did,siid,piid=parts
  dmap=self._did_values.get(did)
  if dmap is None:
   self._did_values[did]={(siid,piid):value}
  else:
   dmap[(siid,piid)]=value
 def __delitem__(self,key):
  parts=_unpack_prop_key(key)
  if parts is None:
   raise KeyError(key)
  did,siid,piid=parts
  dmap=self._did_values.get(did)
  if dmap is None:
   raise KeyError(key)
  del dmap[(siid,piid)]
  if not dmap:
   self._did_values.pop(did,None)
 def __iter__(self):
  for did,dmap in list(self._did_values.items()):
   for siid,piid in list(dmap):
    yield PropKey(did,siid,piid)
 def __len__(self):
  return sum(len(dmap)for dmap in self._did_values.values())
 def __contains__(self,key):
  parts=_unpack_prop_key(key)
  if parts is None:
   return False
  did,siid,piid=parts
  dmap=self._did_values.get(did)
  return dmap is not None and(siid,piid)in dmap
def _offline_vote_is_authoritative(orig,did):
 if orig is None:
  return True
 auth_fn=getattr(orig,"is_device_offline_authoritative",None)
 if callable(auth_fn):
  return bool(auth_fn(did))
 health=getattr(orig,"health",None)
 if health is not None and getattr(health,"connected",True)is False:
  return False
 return True
_MAX_TRACKED_PROP_KEYS=16384
_UNCONFIRMED_DEFAULT_MAX_AGE_S=300.0
_UNCONFIRMED_SWEEP_INTERVAL_S=30.0
_DURATION_PROP_NAMES=("no-one-duration","has-someone-duration")
_UNOCCUPIED_VALS=frozenset({0,"0","No One","no one","no_one","none","无人"})
class Hub:
 def __init__(self,bus,router,*,spec_loader=None,overrides=None,validate=True):
  self.bus=bus
  self.router=router
  self.specs=spec_loader
  self.overrides=overrides
  self.validate=validate
  self._devices={}
  self._devices_view=None
  self._children_idx=None
  self._did_values={}
  self._write_ts={}
  self._write_seq=0
  self._last_write_seq={}
  self._last_device_ts={}
  self._unconfirmed_writes={}
  self._unconfirmed_prev={}
  self._unconfirmed_by_did={}
  self._unconfirmed_indexed_len=0
  self._last_unconfirmed_sweep_ts=-999.0
  self._write_fail_count={}
  self._recovery_dirty={}
  self._spec_tasks={}
  self._dev_specs={}
  self._virtual_index=OrderedDict()
  self._bridging=set()
  self._bridging_events=set()
  self.spec_errors={}
  self.refresh_filter=None
  self._device_listeners=()
  self._spec_listeners=()
  self._unsubs=[]
  self._avail_origins=weakref.WeakValueDictionary()
  self._all_origins=weakref.WeakValueDictionary()
  self._origin_tokens=weakref.WeakKeyDictionary()
  self._known_origin_tokens=set()
  self._next_origin_token=0
  self._lan_verify_tasks={}
  self._lan_verify_last_ts=OrderedDict()
 @property
 def _state(self):
  return _HubStateView(self._did_values)
 def start(self):
  if self._unsubs:
   return
  self._unsubs=[self.bus.subscribe(topics.DEVICES,self._on_devices),self.bus.subscribe(topics.PROP,self._on_prop),self.bus.subscribe(topics.EVENT,self._on_event),self.bus.subscribe(topics.AVAILABILITY,self._on_avail)]
 def stop(self):
  for u in self._unsubs:
   u()
  self._unsubs.clear()
  for t in list(self._spec_tasks.values()):
   if not t.done():
    t.cancel()
  self._spec_tasks.clear()
  for t in list(self._lan_verify_tasks.values()):
   if not t.done():
    t.cancel()
  self._lan_verify_tasks.clear()
  self._lan_verify_last_ts.clear()
 def forget_device(self,did,*,keep_device=False):
  if not did:
   return
  self.forget_devices((did,),keep_device=keep_device)
 def forget_devices(self,dids,*,keep_device=False):
  did_set={d for d in dids if d}
  if not did_set:
   return
  for did in did_set:
   self._did_values.pop(did,None)
   self._write_fail_count.pop(did,None)
   self._recovery_dirty.pop(did,None)
   self.spec_errors.pop(did,None)
   self._dev_specs.pop(did,None)
   vt=self._lan_verify_tasks.pop(did,None)
   if vt is not None and not vt.done():
    vt.cancel()
   self._lan_verify_last_ts.pop(did,None)
   t=self._spec_tasks.pop(did,None)
   if t is not None and not t.done():
    t.cancel()
   uw_keys=self._unconfirmed_by_did.pop(did,None)
   if uw_keys:
    for k in uw_keys:
     self._unconfirmed_writes.pop(k,None)
     self._unconfirmed_prev.pop(k,None)
  if self._unconfirmed_writes:
   for k in[k for k in self._unconfirmed_writes if k.did in did_set]:
    self._unconfirmed_writes.pop(k,None)
    self._unconfirmed_prev.pop(k,None)
  if self._unconfirmed_prev:
   for k in[k for k in self._unconfirmed_prev if k.did in did_set]:
    self._unconfirmed_prev.pop(k,None)
  self._unconfirmed_indexed_len=len(self._unconfirmed_writes)
  for store_map in(self._write_ts,self._last_write_seq,self._last_device_ts):
   if store_map:
    for k in[k for k in store_map if k.did in did_set]:
     store_map.pop(k,None)
  if self._bridging:
   self._bridging={k for k in self._bridging if k.did not in did_set}
  if not keep_device:
   removed_any=False
   for did in did_set:
    if self._devices.pop(did,None)is not None:
     removed_any=True
   if removed_any:
    self._devices_view=None
    self._children_idx=None
 async def __aenter__(self):
  self.start()
  return self
 async def __aexit__(self,*exc):
  self.stop()
 def _add_listener(self,attr,cb):
  setattr(self,attr,(*getattr(self,attr),cb))
  def _unsub():
   cur=getattr(self,attr)
   try:
    idx=cur.index(cb)
   except ValueError:
    return
   setattr(self,attr,cur[:idx]+cur[idx+1:])
  return _unsub
 def on_device(self,cb):
  return self._add_listener("_device_listeners",cb)
 def on_spec(self,cb):
  return self._add_listener("_spec_listeners",cb)
 def _emit_device(self,info,is_new):
  for cb in self._device_listeners:
   try:
    cb(info,is_new)
   except Exception:
    _LOG.exception("device listener failed")
 @property
 def devices(self):
  view=self._devices_view
  if view is None:
   view=self._devices_view=MappingProxyType({did:r.info for did,r in self._devices.items()})
  return view
 def device(self,did):
  r=self._devices.get(did)
  return r.info if r else None
 def device_record(self,did):
  return self._devices.get(did)
 def device_capabilities(self,did):
  r=self._devices.get(did)
  return r.capabilities if r else None
 def control_authority(self,did):
  r=self._devices.get(did)
  return r.control if r else None
 def sources(self,did):
  r=self._devices.get(did)
  return set(r.sources)if r else set()
 def sources_view(self,did):
  r=self._devices.get(did)
  if r is None or not r.sources:
   return _EMPTY_FROZENSET
  frozen=r._sources_frozen
  if frozen is None or len(frozen)!=len(r.sources):
   frozen=r._sources_frozen=frozenset(r.sources)
  return frozen
 def detach_sources(self,did,sources):
  r=self._devices.get(did)
  if r is None:
   return False
  drop=set(sources)
  if not drop:
   return False
  changed=False
  if r.sources&drop:
   r.sources.difference_update(drop)
   r._sources_frozen=None
   changed=True
  for ak in[k for k in r.availability if k in drop or(isinstance(k,tuple)and len(k)>=1 and k[0]in drop)]:
   r.availability.pop(ak,None)
   changed=True
  src_seen=getattr(r.availability_state,"source_last_seen",None)
  if isinstance(src_seen,dict):
   for s in drop:
    src_seen.pop(s,None)
  if changed:
   r.control.recompute_roles(r.availability)
  return changed
 def children(self,parent_did):
  idx=self._children_idx
  if idx is None:
   idx={}
   for r in self._devices.values():
    p=r.info.parent_did
    if p:
     idx.setdefault(p,[]).append(r.info)
   self._children_idx=idx
  return list(idx.get(parent_did,()))
 def merge_devices(self,source,infos,*,origin=None):
  now=time.monotonic()
  for info in infos:
   if not info.did:
    continue
   is_new,changed,merged_info=self._merge_one_rec(source,info,origin=origin,now=now)
   if changed and self._device_listeners:
    self._emit_device(merged_info,is_new)
 def _merge_one_rec(self,source,new,*,origin=None,now):
  did=new.did
  rec=self._devices.get(did)
  writable_flag=new.extra.get("writable")if(new.extra and "writable" in new.extra)else None
  if rec is None:
   info=DeviceInfo(did=did,model="")
   rec=DeviceRecord(info=info,last_seen=now)
   self._devices[did]=rec
   self._devices_view=None
   self._children_idx=None
   if source is not None:
    rec.sources.add(source)
    rec._sources_frozen=None
   rec.availability_state.touch(source,now)
   rec.control.merge_transport_fields(info,new,source)
   rec.identity.merge(info,new,source,is_placeholder_model_fn=is_placeholder_model,is_placeholder_name_fn=is_placeholder_name)
   rec.capabilities.merge(info,new,source)
   if new.extra:
    info_extra=info.extra
    for k,v in new.extra.items():
     if k not in("room","home_id")and v is not None:
      info_extra[k]=v
   if new.online is not None:
    self._set_avail(rec,source,new.online,origin=origin)
   rec.control.update_source(source,writable=writable_flag,availability=rec.availability)
   return True,True,info
  is_new,changed=False,False
  info=rec.info
  rec.last_seen=now
  rec.availability_state.touch(source,now)
  if source is not None and source not in rec.sources:
   rec.sources.add(source)
   rec._sources_frozen=None
  t_changed,parent_changed=rec.control.merge_transport_fields(info,new,source)
  changed|=t_changed
  if parent_changed:
   self._children_idx=None
  id_changed,urn_replaced=rec.identity.merge(info,new,source,is_placeholder_model_fn=is_placeholder_model,is_placeholder_name_fn=is_placeholder_name)
  changed|=id_changed
  if urn_replaced:
   self._dev_specs.pop(did,None)
   rec.capabilities.spec_loaded=False
  changed|=rec.capabilities.merge(info,new,source)
  if new.online is not None:
   changed|=self._set_avail(rec,source,new.online,origin=origin)
  rec.control.update_source(source,writable=writable_flag,availability=rec.availability)
  if new.extra:
   info_extra=info.extra
   for k,v in new.extra.items():
    if k in("room","home_id")or v is None:
     continue
    if k=="urn":
     v_str=v.strip()if isinstance(v,str)else v
     if not v_str or(info.urn and v_str!=info.urn):
      continue
    elif k=="writable":
     if rec.control.writable_sources and not v:
      continue
    if info_extra.get(k)!=v:
     info_extra[k]=v
     changed=True
  return is_new,changed,info
 def _prune_origin_tokens(self):
  live=set(self._all_origins)
  dead=self._known_origin_tokens-live
  if not dead:
   return
  for rec in self._devices.values():
   for k in rec.availability:
    if isinstance(k,tuple)and k[1]in dead:
     dead.discard(k[1])
     if not dead:
      return
  self._known_origin_tokens.difference_update(dead)
 def _origin_key(self,source,origin):
  if origin is None:
   return source
  try:
   oid=self._origin_tokens.get(origin)
   if oid is None:
    self._next_origin_token+=1
    oid=self._next_origin_token
    self._origin_tokens[origin]=oid
   self._all_origins[oid]=origin
   self._known_origin_tokens.add(oid)
   if len(self._known_origin_tokens)>len(self._all_origins)+64:
    self._prune_origin_tokens()
  except TypeError:
   oid=id(origin)
  if callable(getattr(origin,"is_device_confirmed_online",None)):
   with contextlib.suppress(TypeError):
    self._avail_origins[oid]=origin
  return(source,oid)
 def _pick_liveness_key(self,did):
  dmap=self._did_values.get(did)
  if dmap:
   pv_21=dmap.get((2,1))
   if pv_21 is not None and pv_21.code==0:
    return PropKey(did,2,1)
   ok_keys=[(siid,piid)for(siid,piid),pv in dmap.items()if pv.code==0]
   if ok_keys:
    for siid,piid in ok_keys:
     if siid==2:
      return PropKey(did,siid,piid)
    siid,piid=ok_keys[0]
    return PropKey(did,siid,piid)
  spec=self._dev_specs.get(did)
  if spec is not None:
   p21=spec.prop(2,1)
   if p21 is not None and getattr(p21,"readable",False):
    return PropKey(did,2,1)
   fallback_key=None
   services=getattr(spec,"services",None)or{}
   for svc in services.values():
    svc_siid=int(getattr(svc,"siid",0)or 0)
    props=getattr(svc,"properties",None)or{}
    for p in props.values():
     if not getattr(p,"readable",False):
      continue
     pk=PropKey(did,int(getattr(p,"siid",svc_siid)),int(getattr(p,"piid",0)))
     if pk.siid==2:
      return pk
     if fallback_key is None:
      fallback_key=pk
   if fallback_key is not None:
    return fallback_key
  return PropKey(did,2,1)
 def _has_connected_realtime_online(self,avail):
  for k,v in avail.items():
   if v is not True:
    continue
   k_src=k[0]if isinstance(k,tuple)else k
   if k_src not in(TransportKind.CENTRAL_MIPS,TransportKind.CLOUD_MQTT):
    continue
   if isinstance(k,tuple):
    orig=self._all_origins.get(k[1])
    if(orig is not None and not getattr(orig,"_stopped",False)and not getattr(orig,"_stopping",False)and bool(getattr(orig,"connected",getattr(getattr(orig,"health",None),"connected",True)))):
     return True
   else:
    trs=[t for t in(getattr(self.router,"transports",())or())if getattr(t,"kind",None)is k_src]
    if not trs or any(not getattr(t,"_stopped",False)and not getattr(t,"_stopping",False)and bool(getattr(t,"connected",getattr(getattr(t,"health",None),"connected",True)))for t in trs):
     return True
  return False
 def _lan_verify_candidates(self,did):
  cloud_trs=[]
  for t in getattr(self.router,"transports",())or():
   if getattr(t,"_stopping",False)or getattr(t,"_stopped",False):
    continue
   kind=getattr(t,"kind",None)
   can_reach=getattr(t,"can_reach",None)
   if not callable(can_reach):
    continue
   if(kind is TransportKind.CLOUD_HTTP and getattr(getattr(t,"health",None),"connected",False)and callable(getattr(t,"probe_device_live",None))and can_reach(did)):
    cloud_trs.append(t)
  return cloud_trs
 def _sole_miio_lan_offline_origin(self,did,false_entries):
  if not false_entries:
   return None
  for k,_orig in false_entries:
   is_miio=k is TransportKind.MIIO_LAN or(isinstance(k,tuple)and k[0]is TransportKind.MIIO_LAN)
   if not is_miio:
    return None
  return false_entries[0][1]
 def _schedule_lan_offline_verify(self,did,miio_origin):
  cur=self._lan_verify_tasks.get(did)
  if cur is not None and not cur.done():
   return True
  if did in self._lan_verify_last_ts:
   self._lan_verify_last_ts.move_to_end(did)
  elif len(self._lan_verify_last_ts)>=4096:
   self._lan_verify_last_ts.popitem(last=False)
  self._lan_verify_last_ts[did]=time.monotonic()
  try:
   loop=asyncio.get_running_loop()
  except RuntimeError:
   return False
  task=loop.create_task(self._verify_lan_offline(did,miio_origin=miio_origin))
  self._lan_verify_tasks[did]=task
  def _cleanup(done):
   if self._lan_verify_tasks.get(did)is done:
    self._lan_verify_tasks.pop(did,None)
  task.add_done_callback(_cleanup)
  return True
 def _finalize_lan_offline(self,did,miio_origin):
  rec=self._devices.get(did)
  if rec is None or rec.info.online is False:
   return
  key=self._origin_key(TransportKind.MIIO_LAN,miio_origin)
  if rec.availability.get(key)is not False:
   return
  changed=self._set_avail(rec,TransportKind.MIIO_LAN,False,origin=miio_origin,_bypass_lan_verify=True)
  if changed and rec.info.online is False:
   if self._device_listeners:
    self._emit_device(rec.info,False)
   self.bus.publish(topics.AVAILABILITY,topics.AvailEvent(did,False,TransportKind.MIIO_LAN,origin=miio_origin))
 async def _verify_lan_offline(self,did,*,miio_origin):
  key=self._pick_liveness_key(did)
  cloud_trs=self._lan_verify_candidates(did)
  for ct in cloud_trs:
   verdict=None
   with contextlib.suppress(TimeoutError,Exception):
    verdict=await asyncio.wait_for(ct.probe_device_live(did,key),timeout=_LAN_VERIFY_TIMEOUT_S)
   if verdict is True:
    reprobe=getattr(miio_origin,"probe_device_now",None)
    if callable(reprobe):
     await asyncio.sleep(_LAN_VERIFY_REPROBE_DELAY_S)
     with contextlib.suppress(Exception):
      await reprobe(did,timeout=1.5)
    return
   if verdict is False:
    self._finalize_lan_offline(did,miio_origin)
    return
  self._finalize_lan_offline(did,miio_origin)
 def _set_avail(self,rec,source,online,*,origin=None,_bypass_lan_verify=False):
  key=self._origin_key(source,origin)
  online=bool(online)
  avail=rec.availability
  cleared=avail.pop(None,None)is not None if source is not None else False
  if self._known_origin_tokens:
   stale=[k for k in avail if isinstance(k,tuple)and k[1]in self._known_origin_tokens and(k[1]not in self._all_origins or getattr(self._all_origins[k[1]],"_stopped",False)is True)]
   for sk in stale:
    avail.pop(sk,None)
    cleared=True
   if stale and len(self._known_origin_tokens)>len(self._all_origins):
    self._prune_origin_tokens()
  if not cleared and avail.get(key)is online and rec.info.online is online:
   return False
  avail[key]=online
  if len(avail)==1:
   merged=online
  else:
   has_confirmed=False
   has_unconfirmed_true=False
   has_active_false=False
   false_entries=[]
   unconfirmed_mesh=[]
   for k,v in avail.items():
    if v is True:
     is_mesh=k is TransportKind.ESPHOME_MESH or(isinstance(k,tuple)and k[0]is TransportKind.ESPHOME_MESH)
     orig=self._avail_origins.get(k[1])if isinstance(k,tuple)else None
     if orig is not None and not orig.is_device_confirmed_online(rec.info.did):
      has_unconfirmed_true=True
      if is_mesh:
       unconfirmed_mesh.append(orig)
     else:
      has_confirmed=True
    elif v is False:
     orig_all=self._all_origins.get(k[1])if isinstance(k,tuple)else None
     if _offline_vote_is_authoritative(orig_all,rec.info.did):
      has_active_false=True
      false_entries.append((k,orig_all))
   if has_confirmed:
    merged=True
   elif has_active_false:
    deferred=False
    if(not _bypass_lan_verify and has_unconfirmed_true and rec.info.online is not False):
     miio_orig=self._sole_miio_lan_offline_origin(rec.info.did,false_entries)
     if miio_orig is not None:
      if(self._has_connected_realtime_online(avail)or is_sleepy_device_info(rec.info)or _is_battery_only_spec(self._dev_specs.get(rec.info.did))):
       deferred=True
      elif self._lan_verify_candidates(rec.info.did):
       deferred=self._schedule_lan_offline_verify(rec.info.did,miio_orig)
    if deferred:
     merged=True
    else:
     merged=False
     for orig in unconfirmed_mesh:
      mark=getattr(orig,"mark_device_unreachable",None)
      if callable(mark):
       mark(rec.info.did,emit=False)
   elif has_unconfirmed_true:
    merged=True
   else:
    merged=False
  now=time.monotonic()
  rec.availability_state.touch(source,now)
  if merged is True:
   self._write_fail_count.pop(rec.info.did,None)
  if rec.info.online!=merged:
   prev_online=rec.info.online
   rec.info.online=merged
   rec.availability_state.set_merged_online(merged,now)
   rec.control.recompute_roles(avail)
   if prev_online is False and merged is True:
    self._recovery_dirty[rec.info.did]=now
   return True
  rec.control.recompute_roles(avail)
  return False
 def _on_devices(self,payload):
  origin=None if type(payload)is tuple else getattr(payload,"origin",None)
  source,infos=payload
  self.merge_devices(source,infos,origin=origin)
 def _on_avail(self,payload):
  origin=None if type(payload)is tuple else getattr(payload,"origin",None)
  did,online,source=payload
  rec=self._devices.get(did)
  if rec is None:
   return
  if self._set_avail(rec,source,bool(online),origin=origin)and self._device_listeners:
   self._emit_device(rec.info,False)
 def _bridge_ble_button_event(self,did,ev):
  ev_key=(did,getattr(ev,"siid",None),getattr(ev,"eiid",None))
  if ev_key in self._bridging_events:
   return
  spec=self._dev_specs.get(did)
  if spec is None:
   return
  press=None
  button=None
  for a in getattr(ev,"args",None)or():
   if not isinstance(a,Mapping):
    continue
   if press is None:
    raw_p=a.get("press")or a.get("action")or(a.get("value")if a.get("piid")==1 and isinstance(a.get("value"),str)else None)
    if isinstance(raw_p,str)and raw_p.strip():
     press=raw_p.strip().lower()
   if button is None:
    raw_b=a.get("button")
    if isinstance(raw_b,int)and not isinstance(raw_b,bool):
     button=raw_b
  if not press:
   return
  want_names=_BLE_BUTTON_EVENT_NAMES.get(press)
  if want_names is None:
   return
  primary_svcs=[svc for svc in spec.services.values()if svc.name in("switch-sensor-for-ble","switch-sensor")]
  other_svcs=[svc for svc in spec.services.values()if svc.name not in("switch-sensor-for-ble","switch-sensor")]
  target=None
  for svc in(*primary_svcs,*other_svcs):
   for e in svc.events.values():
    if(e.siid,e.eiid)==(_BLE_BUTTON_VIRTUAL_SIID,_BLE_BUTTON_VIRTUAL_EIID):
     continue
    if e.name.lower()in want_names:
     target=e
     break
   if target is not None:
    break
  if target is None:
   return
  bridged_args=([{"piid":target.arguments[0],"value":button}]if target.arguments and button is not None else[])
  ts=getattr(ev,"ts",None)
  eff_ts=time.monotonic()if ts is None else float(ts)
  self._bridging_events.add(ev_key)
  try:
   self.bus.publish(topics.EVENT,Event(did=did,siid=target.siid,eiid=target.eiid,args=bridged_args,ts=eff_ts,source=getattr(ev,"source",None)))
  finally:
   self._bridging_events.discard(ev_key)
 def _on_event(self,ev):
  did=getattr(ev,"did",None)
  if not did:
   return
  ev_siid=getattr(ev,"siid",None)
  ev_eiid=getattr(ev,"eiid",None)
  if ev_siid==_BLE_BUTTON_VIRTUAL_SIID and ev_eiid==_BLE_BUTTON_VIRTUAL_EIID:
   self._bridge_ble_button_event(did,ev)
   return
  if ev_siid==6 and ev_eiid==2:
   self._bridge_ble_button_event(did,ev)
  if ev_siid!=S400_EVENT_SIID or ev_eiid!=S400_EVENT_EIID:
   return
  rec=self._devices.get(did)
  if rec is None or not is_s400_model(rec.info.model):
   return
  raw=extract_s400_event_raw(getattr(ev,"args",None))
  decoded=decode_s400_packed(raw)
  if not decoded:
   return
  ts=getattr(ev,"ts",None)
  eff_ts=time.monotonic()if ts is None else float(ts)
  source=getattr(ev,"source",None)
  origin=getattr(ev,"origin",None)
  for piid,val in decoded.items():
   pv=PropValue(key=PropKey(did,S400_VIRTUAL_SIID,piid),value=val,code=0,ts=eff_ts,source=source,origin=origin)
   if not self._unsubs:
    self._store(pv)
   self.bus.publish(topics.PROP,pv)
 def _on_prop(self,pv):
  if type(pv)is not PropValue and not isinstance(pv,PropValue):
   return
  if pv.code!=0:
   return
  key=pv.key
  if self._bridging and key in self._bridging:
   self._store(pv)
   return
  siid=key.siid
  did=key.did
  if self._write_fail_count:
   self._write_fail_count.pop(did,None)
  if siid==_VIRTUAL_SENSOR_SIID:
   dmap=self._did_values.get(did)
   prev=dmap.get((siid,key.piid))if dmap is not None else None
   if self._store(pv):
    if prev is not None and prev.code==0:
     dmap_after=self._did_values.get(did)
     stored=dmap_after.get((siid,key.piid))if dmap_after is not None else pv
     if(stored is not None and type(prev.value)is type(stored.value)and prev.value==stored.value and stored.ts<=prev.ts):
      return
    self._bridge_virtual_prop(pv,key.piid)
   return
  if _is_ble_virtual_pv(pv):
   vpiid=_BLE_TO_VIRTUAL_PIID.get((siid,key.piid))
   if vpiid is not None:
    spec=self._dev_specs.get(did)
    if spec is None:
     self._store(pv,_spec=None)
     return
    val_raw=pv.value
    ble_adapter_val=(isinstance(val_raw,bool)if vpiid in(5,6,8,9,20,33,34)else(isinstance(val_raw,(int,float))and not isinstance(val_raw,bool)))
    if ble_adapter_val:
     hit=self._virtual_target(spec,vpiid)
     if hit is not None:
      if hit[0]==siid and hit[1]==key.piid:
       self._store(pv,_spec=spec)
      else:
       self._bridge_virtual_prop(pv,vpiid)
      return
     p=spec.prop(siid,key.piid)
     if p is not None and(p.format!="bool" or isinstance(val_raw,bool)):
      self._store(pv,_spec=spec)
     elif p is None:
      self._store(pv,_spec=None)
     return
   else:
    spec=self._dev_specs.get(did)
    if spec is not None and spec.prop(siid,key.piid)is None:
     self._store(pv,_spec=None)
     return
  did_values=self._did_values
  dmap=did_values.get(did)
  sp_key=(siid,key.piid)
  cur=dmap.get(sp_key)if dmap is not None else None
  ts=pv.ts
  if cur is not None and cur.ts>ts:
   if _LOG.isEnabledFor(logging.DEBUG):
    _LOG.debug("hub prop drop stale %s %d:%d=%r src=%s",did,siid,key.piid,pv.value,getattr(pv.source,"value",pv.source))
   return
  val=pv.value
  dev_specs=self._dev_specs
  if dev_specs:
   spec=dev_specs.get(did)
   if spec is not None:
    pv,_=_decode_pv_with_spec(spec,key,pv,val)
  if _LOG.isEnabledFor(logging.DEBUG):
   _LOG.debug("hub prop %s %d:%d=%r src=%s",did,siid,key.piid,pv.value,getattr(pv.source,"value",pv.source))
  if dmap is None:
   did_values[did]={sp_key:pv}
  else:
   dmap[sp_key]=pv
  if ts>=self._last_device_ts.get(key,0.0):
   self._last_device_ts[key]=ts
   if len(self._last_device_ts)>_MAX_TRACKED_PROP_KEYS:
    self._prune_prop_tracking()
  if self._unconfirmed_writes:
   self._discard_unconfirmed(key)
  if dev_specs:
   self._backfill_occupancy_from_duration_prop(pv)
 def _backfill_occupancy_from_duration_prop(self,pv):
  val=pv.value
  if isinstance(val,bool)or not isinstance(val,(int,float))or not math.isfinite(val)or val<=0:
   return
  did=pv.key.did
  spec=self._dev_specs.get(did)
  if spec is None:
   return
  prop=spec.prop(pv.key.siid,pv.key.piid)
  if prop is None or prop.name not in _DURATION_PROP_NAMES:
   return
  dmap=self._did_values.get(did)
  if dmap is None:
   return
  is_occupied=prop.name=="has-someone-duration"
  opp_name="no-one-duration" if is_occupied else "has-someone-duration"
  occ_prop=None
  opp_prop=None
  for p in spec.iter_props():
   if p.siid!=pv.key.siid:
    continue
   if p.name=="occupancy-status" and occ_prop is None:
    occ_prop=p
   elif p.name==opp_name and opp_prop is None:
    opp_prop=p
  if occ_prop is None:
   hit_occ=self._virtual_target(spec,23)or self._virtual_target(spec,6)
   if hit_occ is not None and hit_occ[2].name=="occupancy-status":
    occ_prop=hit_occ[2]
  if opp_prop is None:
   hit_opp=self._virtual_target(spec,21 if opp_name=="no-one-duration" else 22)
   if hit_opp is not None:
    opp_prop=hit_opp[2]
  if occ_prop is not None:
   cur_occ=dmap.get((occ_prop.siid,occ_prop.piid))
   need_occ=(cur_occ is None or cur_occ.code!=0 or(pv.ts>=cur_occ.ts and((cur_occ.value in _UNOCCUPIED_VALS)if is_occupied else(cur_occ.value not in _UNOCCUPIED_VALS))))
   if need_occ:
    raw_occ=is_occupied if occ_prop.is_bool else(1 if is_occupied else 0)
    tkey=PropKey(did,occ_prop.siid,occ_prop.piid)
    synth=PropValue(key=tkey,value=raw_occ,code=0,ts=pv.ts,source=pv.source,origin=pv.origin)
    self._bridging.add(tkey)
    try:
     self.bus.publish(topics.PROP,synth)
    finally:
     self._bridging.discard(tkey)
  if opp_prop is not None:
   cur_opp=dmap.get((opp_prop.siid,opp_prop.piid))
   if cur_opp is None or cur_opp.code!=0:
    opp_key=PropKey(did,opp_prop.siid,opp_prop.piid)
    synth_opp=PropValue(key=opp_key,value=0,code=0,ts=pv.ts,source=pv.source,origin=pv.origin)
    self._bridging.add(opp_key)
    try:
     self.bus.publish(topics.PROP,synth_opp)
    finally:
     self._bridging.discard(opp_key)
 def _backfill_occupancy_from_durations(self,did):
  dmap=self._did_values.get(did)
  spec=self._dev_specs.get(did)
  if not dmap or spec is None:
   return
  candidates=[]
  for(s,p),pv in list(dmap.items()):
   if(pv.code!=0 or isinstance(pv.value,bool)or not isinstance(pv.value,(int,float))or not math.isfinite(pv.value)or pv.value<=0):
    continue
   prop=spec.prop(s,p)
   if prop is not None and prop.name in _DURATION_PROP_NAMES:
    candidates.append(pv)
  candidates.sort(key=lambda item:item.ts)
  for pv in candidates:
   self._backfill_occupancy_from_duration_prop(pv)
 def _virtual_target(self,spec,vpiid):
  sid=id(spec)
  entry=self._virtual_index.get(sid)
  if entry is not None and entry[0]is spec:
   self._virtual_index.move_to_end(sid)
  if entry is None or entry[0]is not spec:
   self._virtual_index.pop(sid,None)
   while len(self._virtual_index)>=512:
    self._virtual_index.popitem(last=False)
   by_name={}
   for p in spec.iter_props():
    if(p.readable or p.notifiable)and p.name not in by_name:
     by_name[p.name]=p
   is_occ_spec=("occupancy-status" in by_name)or any(s.name=="occupancy-sensor" for s in spec.services.values())
   idx={}
   for k,names in _VIRTUAL_PROP_NAMES.items():
    for want in names:
     if k in(20,24)and want in("customized-property-1","customized-property-2")and not is_occ_spec:
      continue
     p=by_name.get(want)
     if p is None:
      continue
     if k in(23,24)and not(p.is_numeric and not p.is_bool):
      continue
     idx[k]=(p.siid,p.piid,p)
     break
   self._virtual_index[sid]=(spec,idx)
  else:
   idx=entry[1]
  return idx.get(vpiid)
 def _bridge_virtual_prop(self,pv,vpiid=None):
  spec=self._dev_specs.get(pv.key.did)
  if spec is None:
   return
  eff_vpiid=pv.key.piid if vpiid is None else vpiid
  hit=self._virtual_target(spec,eff_vpiid)
  if hit is None:
   return
  siid,piid,prop=hit
  val=pv.value
  if eff_vpiid==7 and prop.unit=="minutes" and isinstance(val,(int,float))and not isinstance(val,bool):
   val=int(round(val/60.0))
  elif eff_vpiid in(21,22)and prop.unit=="seconds" and isinstance(val,(int,float))and not isinstance(val,bool):
   val=int(val)*60
  if isinstance(val,bool)and not prop.is_bool and prop.is_numeric:
   val=int(val)
  elif isinstance(val,int)and not isinstance(val,bool)and prop.is_bool:
   val=bool(val)
  target_key=PropKey(pv.key.did,siid,piid)
  bridged=PropValue(key=target_key,value=val,code=0,ts=pv.ts,source=pv.source)
  self._bridging.add(target_key)
  try:
   self.bus.publish(topics.PROP,bridged)
  finally:
   self._bridging.discard(target_key)
 def _replay_virtual_props(self,did):
  dmap=self._did_values.get(did)
  if not dmap:
   return
  spec=self._dev_specs.get(did)
  vkeys=[]
  for s,p in dmap:
   if s==_VIRTUAL_SENSOR_SIID:
    vkeys.append((PropKey(did,s,p),p))
   elif 2<=s<=5:
    vpiid=_BLE_TO_VIRTUAL_PIID.get((s,p))
    if vpiid is not None:
     vkeys.append((PropKey(did,s,p),vpiid))
  for vk,vpiid in sorted(vkeys,key=lambda item:(item[0].siid,item[0].piid)):
   pv=dmap.get((vk.siid,vk.piid))
   if pv is None or pv.code!=0:
    continue
   if vk.siid!=_VIRTUAL_SENSOR_SIID:
    if not _is_ble_virtual_pv(pv):
     continue
    hit=self._virtual_target(spec,vpiid)if spec is not None else None
    if hit is None:
     if spec is not None and spec.prop(vk.siid,vk.piid)is None:
      continue
     dmap.pop((vk.siid,vk.piid),None)
     continue
    if(hit[0],hit[1])!=(vk.siid,vk.piid):
     dmap.pop((vk.siid,vk.piid),None)
    else:
     continue
   self._bridge_virtual_prop(pv,vpiid)
  self._backfill_occupancy_from_durations(did)
 def _prune_write_ts(self,now):
  wts=self._write_ts
  if len(wts)==1:
   k,t=next(iter(wts.items()))
   if now-t>=2.5:
    del wts[k]
  else:
   for k in[k for k,t in wts.items()if now-t>=2.5]:
    del wts[k]
 def _store(self,pv,*,kind="push",_spec=_UNSET,read_t0=None):
  if pv.code!=0:
   return False
  key=pv.key
  did=key.did
  sp_key=(key.siid,key.piid)
  did_values=self._did_values
  dmap=did_values.get(did)
  cur=dmap.get(sp_key)if dmap is not None else None
  is_push=kind=="push"
  if not is_push and kind=="read":
   if read_t0 is not None and cur is not None and cur.ts>=read_t0:
    return False
   if self._write_ts:
    self._prune_write_ts(time.monotonic())
    if key in self._write_ts:
     return False
  ts=pv.ts
  if cur is not None and cur.ts>ts:
   return False
  val=pv.value
  spec=(self._dev_specs.get(did)if self._dev_specs else None)if _spec is _UNSET else _spec
  if spec is not None:
   pv,_=_decode_pv_with_spec(spec,key,pv,val)
  if dmap is None:
   did_values[did]={sp_key:pv}
  else:
   dmap[sp_key]=pv
  if kind!="write" or pv.origin!=CLIENT_FILLED_ORIGIN:
   prev_dev_ts=self._last_device_ts.get(key,0.0)
   if ts>=prev_dev_ts:
    self._last_device_ts[key]=ts
    if len(self._last_device_ts)>_MAX_TRACKED_PROP_KEYS:
     self._prune_prop_tracking()
  if self._unconfirmed_writes:
   if is_push:
    self._discard_unconfirmed(key)
   elif kind=="read":
    uw=self._unconfirmed_writes.get(key)
    if uw is not None and(read_t0 is None or read_t0>=uw[0]):
     self._discard_unconfirmed(key)
  return True
 def _prune_prop_tracking(self,max_keys=_MAX_TRACKED_PROP_KEYS):
  devices=self._devices
  if len(self._did_values)>max(256,len(devices)*2):
   for orphan_did in[d for d in self._did_values if d not in devices]:
    self._did_values.pop(orphan_did,None)
  keep_target=max(1,(max_keys*3)//4)
  for store_map in(self._last_device_ts,self._last_write_seq):
   if len(store_map)<=max_keys:
    continue
   orphans=[k for k in store_map if k.did not in devices]
   for k in orphans:
    store_map.pop(k,None)
   if len(store_map)>max_keys:
    drop_n=len(store_map)-keep_target
    oldest=heapq.nsmallest(drop_n,store_map.items(),key=lambda item:item[1])
    for k,_ in oldest:
     store_map.pop(k,None)
 def _sweep_unconfirmed(self,now,max_age_s=_UNCONFIRMED_DEFAULT_MAX_AGE_S):
  self._last_unconfirmed_sweep_ts=now
  stale_all=[(k,wts)for k,(wts,_)in self._unconfirmed_writes.items()if(now-wts)>max_age_s]
  for sk,wts in stale_all:
   had_prev=sk in self._unconfirmed_prev
   prev_pv=self._unconfirmed_prev.get(sk)
   self._discard_unconfirmed(sk)
   if not had_prev:
    continue
   cur_pv=self._get_pv(sk)
   if cur_pv is not None and cur_pv.origin==CLIENT_FILLED_ORIGIN and cur_pv.ts<=wts+1e-6:
    dmap=self._did_values.get(sk.did)
    if dmap is not None:
     if prev_pv is None:
      dmap.pop((sk.siid,sk.piid),None)
     else:
      dmap[(sk.siid,sk.piid)]=prev_pv
      self.bus.publish(topics.PROP,prev_pv)
 def _discard_unconfirmed(self,key):
  self._unconfirmed_prev.pop(key,None)
  if self._unconfirmed_writes.pop(key,None)is not None:
   s=self._unconfirmed_by_did.get(key.did)
   if s is not None:
    s.discard(key)
    if not s:
     self._unconfirmed_by_did.pop(key.did,None)
   self._unconfirmed_indexed_len=len(self._unconfirmed_writes)
 def _get_pv(self,key):
  dmap=self._did_values.get(key.did)
  return dmap.get((key.siid,key.piid))if dmap is not None else None
 def cached(self,key):
  return self._get_pv(key)
 def cached_value(self,did,siid,piid):
  dmap=self._did_values.get(did)
  pv=dmap.get((siid,piid))if dmap is not None else None
  return pv.value if pv is not None else None
 def state(self,did):
  dmap=self._did_values.get(did)
  return{k:pv.value for k,pv in dmap.items()}if dmap else{}
 async def ensure_spec(self,did):
  spec=self._dev_specs.get(did)
  if spec is not None:
   return spec
  tasks=self._spec_tasks
  task=tasks.get(did)
  if task is None:
   task=asyncio.ensure_future(self._resolve_spec(did))
   tasks[did]=task
   def _cleanup(t,d=did):
    if tasks.get(d)is t:
     tasks.pop(d,None)
   task.add_done_callback(_cleanup)
  return await asyncio.shield(task)
 async def _resolve_spec(self,did):
  info=self.device(did)
  if info is None or self.specs is None:
   return None
  try:
   spec=await self.specs.resolve(info.urn or None,info.model or None)
  except SpecError as e:
   _LOG.warning("no spec for %s (%s): %s",did,info.model,e)
   self.spec_errors[did]=str(e)[:200]
   return None
  except Exception as e:
   _LOG.warning("no spec for %s (%s): %s",did,info.model,type(e).__name__)
   self.spec_errors[did]=type(e).__name__
   return None
  self.spec_errors.pop(did,None)
  if not info.urn:
   info.urn=sys.intern(spec.type)if type(spec.type)is str else spec.type
  if(rec:=self._devices.get(did))is not None:
   rec.identity.seed_urn_from_spec(info.urn or "")
   rec.capabilities.spec_loaded=True
   if info.urn and not rec.capabilities.urn:
    rec.capabilities.urn=info.urn
  self._dev_specs[did]=spec
  self._replay_virtual_props(did)
  self._emit_spec(did,spec)
  return spec
 def set_spec(self,did,spec):
  self._dev_specs[did]=spec
  if(rec:=self._devices.get(did))is not None:
   rec.capabilities.spec_loaded=True
  self.spec_errors.pop(did,None)
  self._replay_virtual_props(did)
  self._emit_spec(did,spec)
 def _emit_spec(self,did,spec):
  for cb in self._spec_listeners:
   try:
    cb(did,spec)
   except Exception:
    _LOG.exception("spec listener failed")
 def spec_for(self,did):
  return self._dev_specs.get(did)
 async def entities(self,did):
  spec=self._dev_specs.get(did)
  if spec is None:
   spec=await self.ensure_spec(did)
   if spec is None:
    return[]
  from unihome.core.customizes.store import _shipped as _shipped_customizes,_use_rodata
  from unihome.core.entities import build_entities
  rec=self._devices.get(did)
  if(self.overrides is None and not _use_rodata()and _shipped_customizes.cache_info().currsize==0):
   await asyncio.to_thread(_shipped_customizes)
  return build_entities(spec,rec.info.model if rec else "",self.overrides)
 async def get_props(self,keys,*,max_age=None):
  if not isinstance(keys,list):
   keys=list(keys)
  result={}
  if max_age is None:
   need=keys
  else:
   now=time.monotonic()
   need=[]
   for k in keys:
    cur=self._get_pv(k)
    if cur is not None and now-cur.ts<=max_age:
     result[k]=cur
    else:
     need.append(k)
  if need:
   if self.validate:
    dev_specs=self._dev_specs
    specs_by_did={}
    for k in need:
     did=k.did
     spec=dev_specs.get(did)
     if spec is None:
      if did not in specs_by_did:
       specs_by_did[did]=await self.ensure_spec(did)
      spec=specs_by_did[did]
     p=spec.prop(k.siid,k.piid)if spec else None
     if p is not None:
      check_readable(p)
   read_t0=time.monotonic()
   fetched=await self.router.get_props(need)
   for pv in fetched:
    self._store(pv,kind="read",read_t0=read_t0)
    result[pv.key]=(self._get_pv(pv.key)or pv)if pv.code==0 else pv
   if _LOG.isEnabledFor(logging.DEBUG):
    dids=list(dict.fromkeys(k.did for k in need))[:6]
    errs=[(pv.key.did,pv.key.siid,pv.key.piid,pv.code)for pv in fetched if pv.code!=0][:6]
    _LOG.debug("hub get_props n=%d %.0fms dids=%s errs=%s",len(need),(time.monotonic()-read_t0)*1000.0,dids,errs)
  return[result.get(k)or PropValue(key=k,value=None,code=-1)for k in keys]
 async def get(self,did,siid,piid,*,max_age=None):
  pv=(await self.get_props([PropKey(did,siid,piid)],max_age=max_age))[0]
  if pv.code!=0:
   raise HubError(f"get {did} {siid}.{piid} failed: code {pv.code}")
  return pv.value
 async def set_props(self,did,values,*,clamp=False):
  spec=await self.ensure_spec(did)if self.validate else None
  is_mgl03_gw=None
  out=[]
  for(siid,piid),v in values.items():
   if spec is not None:
    p=spec.prop(siid,piid)
    if p is None:
     if is_mgl03_gw is None:
      dev=self.device(did)
      is_mgl03_gw=bool(dev and str(dev.model or "").lower().startswith("lumi.gateway.mgl03"))
     if siid>=0x10000 or(is_mgl03_gw and(siid,piid)in((3,22),(6,6))):
      out.append(PropValue(key=PropKey(did,siid,piid),value=v))
      continue
     raise SpecValueError(f"{did}: no property {siid}.{piid} in spec")
    check_writable(p)
    v=coerce_value(p,v,clamp=clamp)
   out.append(PropValue(key=PropKey(did,siid,piid),value=v))
  if not out:
   return[]
  self._write_seq+=1
  write_seq=self._write_seq
  t0=time.monotonic()
  try:
   res=await self.router.set_props(out)
  except DeviceOffline:
   self._write_fail_count.pop(did,None)
   if not self._has_live_local_online(did):
    self._mark_write_offline(did)
   raise
  except TransportError:
   if not self._has_live_local_online(did):
    cnt=self._write_fail_count.get(did,0)+1
    if cnt>=2:
     self._write_fail_count.pop(did,None)
     self._mark_write_offline(did)
    else:
     self._write_fail_count[did]=cnt
   raise
  if any(r.code in(0,1)for r in res):
   self._write_fail_count.pop(did,None)
  elif res and all(r.code in DEVICE_OFFLINE_CODES for r in res)and not self._has_live_local_online(did):
   self._write_fail_count.pop(did,None)
   self._mark_write_offline(did)
  if _LOG.isEnabledFor(logging.DEBUG):
   _LOG.debug("hub set_props %s n=%d %.0fms res=%s",did,len(out),(time.monotonic()-t0)*1000.0,[(r.key.siid,r.key.piid,r.code,getattr(r.source,"value",r.source))for r in res])
  sent={pv.key:pv for pv in out}
  now=time.monotonic()
  if self._write_ts:
   self._prune_write_ts(now)
  for r in res:
   if r.key not in sent:
    continue
   rk=r.key
   if r.code in(0,1):
    if r.origin==SUPERSEDED_WRITE_ORIGIN:
     continue
    if write_seq<self._last_write_seq.get(rk,0):
     continue
    self._last_write_seq[rk]=write_seq
    self._write_ts[rk]=now
    echoed=r.code==0 and r.value is not None and r.origin!=CLIENT_FILLED_ORIGIN
    val=r.value if echoed else sent[rk].value
    if not echoed and rk not in self._unconfirmed_prev:
     cur_before=self._get_pv(rk)
     if cur_before is None or cur_before.origin!=CLIENT_FILLED_ORIGIN:
      self._unconfirmed_prev[rk]=cur_before
    self._unconfirmed_writes[rk]=(now,val)
    self._unconfirmed_by_did.setdefault(rk.did,set()).add(rk)
    self._unconfirmed_indexed_len=len(self._unconfirmed_writes)
    last_dev_ts=self._last_device_ts.get(rk,0.0)
    if echoed or last_dev_ts<t0:
     self._store(PropValue(key=rk,value=val,source=r.source,ts=now,origin=r.origin if echoed else CLIENT_FILLED_ORIGIN),kind="write")
  if self._unconfirmed_writes and not(0.0<=(now-self._last_unconfirmed_sweep_ts)<_UNCONFIRMED_SWEEP_INTERVAL_S):
   self._sweep_unconfirmed(now,_UNCONFIRMED_DEFAULT_MAX_AGE_S)
  if len(self._last_write_seq)>_MAX_TRACKED_PROP_KEYS or len(self._last_device_ts)>_MAX_TRACKED_PROP_KEYS:
   self._prune_prop_tracking()
  return res
 def has_fresh_confirmed_online(self,did,*,exclude_source=None,max_age_s=60.0,now=None):
  rec=self._devices.get(did)
  if rec is None:
   return False
  cur_now=time.monotonic()if now is None else float(now)
  for key,online in rec.availability.items():
   if online is not True:
    continue
   k_src=key[0]if isinstance(key,tuple)else key
   if exclude_source is not None and k_src is exclude_source:
    continue
   if not isinstance(k_src,TransportKind):
    continue
   orig=self._avail_origins.get(key[1])if isinstance(key,tuple)else None
   if orig is not None and not orig.is_device_confirmed_online(did):
    continue
   seen_ts=rec.availability_state.source_last_seen.get(k_src)
   if seen_ts is not None and(cur_now-seen_ts)<=max_age_s:
    return True
  return False
 def _has_live_local_online(self,did,*,max_age_s=90.0):
  rec=self._devices.get(did)
  if rec is None:
   return False
  cur_now=time.monotonic()
  for key,online in rec.availability.items():
   if online is not True or not isinstance(key,tuple):
    continue
   k_src,oid=key
   if k_src in(TransportKind.CLOUD_HTTP,TransportKind.CLOUD_MQTT):
    continue
   orig=self._all_origins.get(oid)
   if orig is None or not getattr(getattr(orig,"health",None),"connected",True):
    continue
   if k_src is TransportKind.MIIO_LAN:
    dev=(getattr(orig,"_devs",None)or{}).get(did)
    if(dev is not None and getattr(dev,"online",None)is True and float(getattr(dev,"last_seen",0.0)or 0.0)>0.0 and(cur_now-float(dev.last_seen))<=max_age_s):
     return True
    continue
   if k_src is TransportKind.CENTRAL_MIPS:
    c_dev=(getattr(orig,"_devices",None)or{}).get(did)
    if c_dev is not None and getattr(c_dev,"online",None)is not False:
     return True
   chk=getattr(orig,"is_device_confirmed_online",None)
   if callable(chk)and bool(chk(did)):
    return True
  return False
 def _mark_write_offline(self,did):
  rec=self._devices.get(did)
  if rec is None or rec.info.online is False:
   return
  for k in list(rec.availability):
   rec.availability[k]=False
  now=time.monotonic()
  rec.info.online=False
  rec.availability_state.set_merged_online(False,now)
  rec.control.recompute_roles(rec.availability)
  if self._device_listeners:
   self._emit_device(rec.info,False)
  self.bus.publish(topics.AVAILABILITY,topics.AvailEvent(did,False,None))
 def mark_recovery_needed(self,did):
  if did:
   self._recovery_dirty[did]=time.monotonic()
 def needs_recovery_read(self,did):
  return did in self._recovery_dirty
 def clear_recovery_needed(self,did):
  self._recovery_dirty.pop(did,None)
 def unconfirmed_write_keys(self,did,*,grace_s=3.0,max_age_s=300.0,now=None):
  if not self._unconfirmed_writes:
   return[]
  cur_now=time.monotonic()if now is None else float(now)
  uw_len=len(self._unconfirmed_writes)
  if uw_len!=self._unconfirmed_indexed_len:
   idx_map={}
   for uk in self._unconfirmed_writes:
    idx_map.setdefault(uk.did,set()).add(uk)
   self._unconfirmed_by_did=idx_map
   self._unconfirmed_indexed_len=uw_len
  if not(0.0<=(cur_now-self._last_unconfirmed_sweep_ts)<_UNCONFIRMED_SWEEP_INTERVAL_S):
   self._sweep_unconfirmed(cur_now,max_age_s)
  keys_for_did=self._unconfirmed_by_did.get(did)
  if not keys_for_did:
   return[]
  out=[]
  expired=[]
  for k in tuple(keys_for_did):
   entry=self._unconfirmed_writes.get(k)
   if entry is None:
    keys_for_did.discard(k)
    continue
   age=cur_now-entry[0]
   if age>max_age_s:
    expired.append(k)
   elif age>=grace_s:
    out.append(k)
  if expired:
   for k in expired:
    self._unconfirmed_writes.pop(k,None)
    keys_for_did.discard(k)
   self._unconfirmed_indexed_len=len(self._unconfirmed_writes)
  if not keys_for_did:
   self._unconfirmed_by_did.pop(did,None)
  return out
 def select_catchup_keys(self,did,keys,*,stale_after_s,write_confirm_grace_s=3.0,now=None):
  key_list=list(keys)
  if not key_list:
   return[],""
  if did in self._recovery_dirty:
   return key_list,"recovery"
  cur_now=time.monotonic()if now is None else float(now)
  unconfirmed=set(self.unconfirmed_write_keys(did,grace_s=write_confirm_grace_s,now=cur_now))
  need=[]
  saw_unconfirmed=False
  did_values=self._did_values
  for k in key_list:
   if k in unconfirmed:
    need.append(k)
    saw_unconfirmed=True
    continue
   dmap=did_values.get(k.did)
   pv=dmap.get((k.siid,k.piid))if dmap is not None else None
   if pv is None or(cur_now-float(pv.ts))>=stale_after_s:
    need.append(k)
  if not need:
   return[],""
  return need,("unconfirmed_write" if saw_unconfirmed else "stale")
 async def set(self,did,siid,piid,value,*,clamp=False):
  res=await self.set_props(did,{(siid,piid):value},clamp=clamp)
  bad=[r for r in res if not is_write_ok(r.code)]
  if bad or not res:
   code=bad[0].code if bad else-1
   raise HubError(f"set {did} {siid}.{piid} failed: code {code}")
 async def action(self,did,siid,aiid,params=(),*,clamp=False):
  params=tuple(params)
  if self.validate:
   spec=await self.ensure_spec(did)
   if spec is not None:
    a=spec.action(siid,aiid)
    if a is None:
     raise SpecValueError(f"{did}: no action {siid}.{aiid} in spec")
    params=coerce_action_params(spec,a,params,clamp=clamp)
  return await self.router.call_action(ActionCall(did=did,siid=siid,aiid=aiid,params=params))
 async def refresh(self,did,*,concurrency_keys=8):
  spec=await self.ensure_spec(did)
  if spec is None:
   return[]
  keys=[PropKey(did,p.siid,p.piid)for p in spec.iter_props()if p.readable]
  if callable(self.refresh_filter):
   filtered=self.refresh_filter(did,keys)
   if filtered is not None:
    keys=filtered
  size=concurrency_keys
  batch_size=getattr(self.router,"read_batch_size",None)
  if callable(batch_size):
   try:
    size=max(1,int(batch_size(did,concurrency_keys)))
   except Exception:
    size=concurrency_keys
  if not keys:
   return[]
  if len(keys)<=size:
   return await self.get_props(keys)
  out=[]
  for i in range(0,len(keys),size):
   out.extend(await self.get_props(keys[i:i+size]))
  return out
class HubError(Exception):
 pass
__all__=["DeviceRecord","Hub","HubError","Router","is_placeholder_model","is_placeholder_name"]
