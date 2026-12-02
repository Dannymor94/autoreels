import type {RenderInventory,RenderMode} from "../api/client";

export function validRenderInventory(value:RenderInventory|undefined):value is RenderInventory{
  return !!value&&value.schema_version===1&&typeof value.execution_enabled==="boolean"&&
    Array.isArray(value.modes)&&Array.isArray(value.targets);
}

// Mirror trusted server eligibility; a positive UI result is not authorization.
export function readyTargets(value:RenderInventory|undefined,kind:RenderMode["kind"]|""){
  if(!validRenderInventory(value)||!kind)return [];
  return value.targets.filter(t=>t&&t.kind===kind&&typeof t.target_id==="string"&&/^[a-zA-Z0-9_-]{1,64}$/.test(t.target_id)&&
    t.authorized===true&&t.availability==="ready"&&Array.isArray(t.capabilities)&&t.capabilities.includes("render")&&
    typeof t.adapter_version==="string"&&!!t.adapter_version.trim()&&
    value.targets.filter(x=>x?.target_id===t.target_id).length===1);
}
