import {useEffect,useRef,useState} from "react";
import type {SelectedMedia} from "../lib/localMedia";

/** Explicit browser-only trial. Fixed-size canvas; no URL, upload or stored edit. */
export function LocalImageOverlay({asset,visible}:{asset:SelectedMedia;visible:boolean}){
  const canvas=useRef<HTMLCanvasElement>(null);
  const [state,setState]=useState<"loading"|"ready"|"failed">("loading");
  useEffect(()=>{
    let cancelled=false;
    setState("loading");
    async function decode(){
      let bitmap:ImageBitmap|undefined;
      try{
        if(asset.kind!=="image"||!asset.width||!asset.height||asset.width*asset.height>4194304||
           typeof createImageBitmap!=="function")throw Error("unsupported image");
        bitmap=await createImageBitmap(new Blob([asset.file],{type:"image/png"}));
        if(cancelled)return;
        if(bitmap.width!==asset.width||bitmap.height!==asset.height)throw Error("image dimensions");
        const ctx=canvas.current?.getContext("2d");
        if(!ctx)throw Error("canvas unavailable");
        const ratio=Math.min(512/bitmap.width,512/bitmap.height,1);
        ctx.canvas.width=Math.max(1,Math.round(bitmap.width*ratio));
        ctx.canvas.height=Math.max(1,Math.round(bitmap.height*ratio));
        ctx.drawImage(bitmap,0,0,ctx.canvas.width,ctx.canvas.height);
        setState("ready");
      }catch{if(!cancelled)setState("failed");}
      finally{bitmap?.close();}
    }
    void decode();
    return()=>{cancelled=true;};
  },[asset]);
  return <div data-testid="local-image-overlay" data-state={state} hidden={!visible}
    style={{position:"absolute",left:"10%",top:"10%",width:"35%",height:"35%",pointerEvents:"none"}}>
    <canvas ref={canvas} aria-label="Локальная примерка PNG" hidden={state!=="ready"}
      style={{width:"100%",height:"100%",objectFit:"contain"}}/>
    {state==="failed"&&<span role="status">Не удалось декодировать PNG.</span>}
  </div>;
}
