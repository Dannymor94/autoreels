/** Owner-local draft presets only: no project identifiers, media, config writes or execution. */
import type {ModuleDraft} from "../api/client";
export type ModulePreset={name:string;draft:ModuleDraft};
const key="arl.moduleDraftPresets.v1";
const names=["hook_rescue","filler_cut","two_shot","loudnorm","denoise","music"] as const;
const store=()=>location.protocol==="https:"?sessionStorage:localStorage;
export function makeModulePreset(name:string,draft:unknown):ModulePreset{
  name=name.trim();
  if(!name||name.length>40||/[\u0000-\u001f\u007f]/.test(name)||!draft||typeof draft!=="object"||Array.isArray(draft))throw Error("invalid preset");
  const source=draft as Record<string,unknown>,result:ModuleDraft={};
  if(Object.keys(source).some(k=>!names.some(n=>n===k)))throw Error("unknown module");
  for(const n of names){
    if(!Object.prototype.hasOwnProperty.call(source,n))continue;
    const value=source[n];
    if(value!=="on"&&value!=="off")throw Error("invalid choice");
    result[n]=value;
  }
  if(!Object.keys(result).length)throw Error("empty draft");
  return {name,draft:result};
}
function validate(raw:unknown):ModulePreset[]{
  if(!Array.isArray(raw)||raw.length>12)throw Error("invalid list");
  const seen=new Set<string>();
  return raw.map(item=>{
    if(!item||typeof item!=="object"||Array.isArray(item)||Object.keys(item).length!==2||typeof item.name!=="string")throw Error("invalid item");
    const preset=makeModulePreset(item.name,item.draft),id=preset.name.toLowerCase();
    if(seen.has(id))throw Error("duplicate name");
    seen.add(id);return preset;
  });
}
export function readModulePresets():ModulePreset[]{
  try{
    const raw=store().getItem(key);
    return raw&&raw.length<=8192?validate(JSON.parse(raw)):[];
  }catch{return [];}
}
export function writeModulePresets(presets:ModulePreset[]):void{
  const raw=JSON.stringify(validate(presets));
  if(raw.length>8192)throw Error("preset storage limit");
  store().setItem(key,raw);
}
