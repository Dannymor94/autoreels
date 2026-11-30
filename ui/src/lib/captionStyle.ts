import type {CSSProperties} from "react";
import type {CutPreview} from "../api/client";

// V1 geometry normalized to the exact 96x160 fixture. ASS uses 1080x1920;
// font rasterization and box padding differ, not pixel-exact parity.
export type CustomSubtitleStyle=Extract<NonNullable<CutPreview["subtitle_style"]>,object>;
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
