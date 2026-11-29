/** Bounded browser-local file selection. No decoding, network or persistence. */
export const MAX_FILES=8;
export const MAX_FILE_BYTES=16*1024*1024;
export const MAX_TOTAL_BYTES=32*1024*1024;
export type SelectedMedia={file:File;sha256:string;kind:"image"|"audio"|"video";width?:number;height?:number};
const ascii=(b:Uint8Array,start:number,count:number)=>String.fromCharCode(...b.subarray(start,start+count));
export async function inspectLocalMedia(file:File):Promise<SelectedMedia>{
  if(!globalThis.isSecureContext||!globalThis.crypto?.subtle||!file.size||file.size>MAX_FILE_BYTES||
      !file.name||file.name.length>180||/[\u0000-\u001f\u007f]/.test(file.name))throw Error("unsupported file");
  const suffix=file.name.split(".").pop()?.toLowerCase();
  const h=new Uint8Array(await file.slice(0,33).arrayBuffer());
  let meta:Pick<SelectedMedia,"kind"|"width"|"height">;
  if(suffix==="png"&&h.length===33&&[137,80,78,71,13,10,26,10].every((v,i)=>h[i]===v)&&ascii(h,12,4)==="IHDR"){
    const d=new DataView(h.buffer),width=d.getUint32(16),height=d.getUint32(20);
    if(d.getUint32(8)!==13||!width||!height||width>4096||height>4096)throw Error("PNG bounds");
    meta={kind:"image",width,height};
  }else if(suffix==="wav"&&h.length>=12&&ascii(h,0,4)==="RIFF"&&ascii(h,8,4)==="WAVE"){
    meta={kind:"audio"};
  }else if(suffix==="mp4"&&h.length>=16&&ascii(h,4,4)==="ftyp"){
    const size=new DataView(h.buffer).getUint32(0);
    if(size<16||size>file.size)throw Error("MP4 header");
    meta={kind:"video"};
  }else throw Error("unsupported file header");
  const sha256=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",await file.arrayBuffer())),
    v=>v.toString(16).padStart(2,"0")).join("");
  return {file,sha256,...meta};
}
