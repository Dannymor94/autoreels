import type {CSSProperties} from "react";
import type {CutPreview} from "../api/client";

// V1 geometry normalized to the exact 96x160 fixture. ASS uses 1080x1920;
// font rasterization and box padding differ, not pixel-exact parity.
export type CustomSubtitleStyle=Extract<NonNullable<CutPreview["subtitle_style"]>,object>;
export const CAPTION_W=96,CAPTION_H=160;
export type CaptionPresentation={size:number;bottom:number;color:string;bold:boolean;box:boolean};
export const captionNames={default:"Исходный",classic:"Классика",accent:"Акцент",minimal:"Минимализм"} as const;
export function captionPresentation(style:CutPreview["subtitle_style"]):CaptionPresentation|null{
  if(style&&typeof style==="object")return {size:style.font_size/12,bottom:style.position_v/12,color:"#"+style.text_color,bold:true,box:style.background};
  switch(style){
    case undefined:case null:return null;
    case "classic":return {size:10,bottom:13,color:"#ffffff",bold:true,box:true};
    case "accent":return {size:12,bottom:28,color:"#ffe000",bold:true,box:true};
    case "minimal":return {size:8,bottom:20,color:"#ffffff",bold:false,box:false};
    default:throw Error("Неподдерживаемый стиль субтитров.");
  }
}
/** Draw in the shared fixture coordinate space; the caller sets resolution. */
export function drawStyledCaption(ctx:CanvasRenderingContext2D,text:string,p:CaptionPresentation){
  if(!text)return;
  ctx.save();
  try{
    ctx.textAlign="center";ctx.textBaseline="middle";
    ctx.font=(p.bold?"bold ":"")+p.size+"px sans-serif";
    const y=CAPTION_H-p.bottom-p.size/2;
    if(p.box){
      const width=Math.min(CAPTION_W-2,ctx.measureText(text).width+4);
      ctx.fillStyle="#000000";ctx.fillRect((CAPTION_W-width)/2,y-p.size/2-2,width,p.size+4);
    }else{
      ctx.strokeStyle="#000000";ctx.lineWidth=1;ctx.strokeText(text,CAPTION_W/2,y,CAPTION_W-6);
    }
    ctx.fillStyle=p.color;ctx.fillText(text,CAPTION_W/2,y,CAPTION_W-6);
  }finally{ctx.restore();}
}
// Fallback only when a browser cannot supply a preview canvas.
export function captionCss(p:CaptionPresentation|null):CSSProperties|undefined{
  if(!p)return undefined;
  return {bottom:p.bottom/160*100+"%",fontSize:p.size/96*100+"cqw",fontFamily:"sans-serif",
    fontWeight:p.bold?700:400,color:p.color,background:p.box?"#000000":"transparent",
    lineHeight:1.15,padding:p.box?"1cqw 2cqw":0,textShadow:p.box?"none":"0 1px 2px black",
    left:"50%",right:"auto",transform:"translateX(-50%)",width:"max-content",maxWidth:"94%",overflow:"hidden",whiteSpace:"nowrap"};
}

export function customCaptionDefaults(style:CutPreview["subtitle_style"]):CustomSubtitleStyle{
  if(style&&typeof style==="object")return {...style};
  const p=captionPresentation(style)??captionPresentation("classic")!;
  return {background:p.box,font_size:Math.round(p.size*12),position_v:Math.round(p.bottom*12),text_color:p.color.slice(1).toUpperCase()};
}
export function captionLabel(style:NonNullable<CutPreview["subtitle_style"]>):string{
  return typeof style==="object"?"Свой стиль":captionNames[style];
}
