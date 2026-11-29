import type {CutDemoView,CutPreview} from "../api/client";
export type TextSpan={start:number;end:number;label:string;key:string;sentence:number;window:number};
/** Intersect source cue ranges with each retained window, in output order. */
export function outputTextSpans(plan:CutPreview,sentences:CutDemoView["sentences"]):TextSpan[]{
  return plan.windows.flatMap((w,i)=>sentences.flatMap(s=>{
    if(plan.removed.includes(s.number))return [];
    const start=Math.max(s.start,w.source_start),end=Math.min(s.end,w.source_end);
    if(end<=start)return [];
    const ratio=(w.output_end-w.output_start)/(w.source_end-w.source_start);
    return [{start:w.output_start+(start-w.source_start)*ratio,end:w.output_start+(end-w.source_start)*ratio,label:s.text,key:i+":"+s.number,sentence:s.number,window:i}];
  })).sort((a,b)=>a.start-b.start||a.sentence-b.sentence);
}
