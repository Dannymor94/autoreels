import type { components } from "./types.gen";

export type LocalIntakeView = components["schemas"]["LocalIntakeView"];
export type LocalAnalysisView = components["schemas"]["LocalAnalysisView"];
export type LocalAnalysisStart = components["schemas"]["LocalAnalysisStart"];
export type HealthResponse = components["schemas"]["HealthResponse"];
export type JobInventory = components["schemas"]["JobInventory"];
export type SyntheticJob = components["schemas"]["SyntheticJob"];
export type JobCommand = components["schemas"]["JobCommand"];
export type RenderInventory = components["schemas"]["RenderInventory"];
export type PipelineSettings = components["schemas"]["PipelineSettings"];
export type ModuleSettingsView = components["schemas"]["ModuleSettingsView"];
export type ModuleOption = components["schemas"]["ModuleOption"];
export type ModuleDraft = Partial<Record<ModuleOption["module"], "on" | "off">>;
export type RenderProfile = NonNullable<PipelineSettings["draft_profile"]>;
export type RenderMode = components["schemas"]["RenderMode"];
export type SourceItem = components["schemas"]["SourceItem"];
export type ProjectItem = components["schemas"]["ProjectItem"];
export type ReviewState = components["schemas"]["ReviewState"];
export type ReviewInput = components["schemas"]["ReviewInput"];
export type ComparisonInput = components["schemas"]["ComparisonInput"];
export type ComparisonState = components["schemas"]["ComparisonState"];
export type CutDemoView = components["schemas"]["CutDemoView"];
export type CutCommand = components["schemas"]["CutCommand"];
export type CutPreview = components["schemas"]["CutPreview"];
export type WholeView = components["schemas"]["WholeView"];
export type WholeCommand = components["schemas"]["WholeCommand"];
export type DemoEditorView = components["schemas"]["DemoEditorView"];
export type RegisteredEditorView = components["schemas"]["RegisteredEditorView"];
export type AutocutProposal = components["schemas"]["AutocutProposal"];
export type AutocutSelection = components["schemas"]["AutocutSelection"];
export type TimelineCommand = components["schemas"]["TimelineCommand"];
export type ExportView = components["schemas"]["ExportView"];
export type BatchMemberView = components["schemas"]["BatchMemberView"];
export type ExportCommand = components["schemas"]["ExportCommand"];
export type DemoCommand = components["schemas"]["DemoCommand"];
export type DemoEdit = components["schemas"]["DemoEdit"];
export type ClipPlanView = components["schemas"]["ClipPlanView"];
export type ClipItem = components["schemas"]["ClipItem"];
export type CapabilitiesResponse = components["schemas"]["CapabilitiesResponse"];
export type SourceMetaOut = components["schemas"]["SourceMetaOut"];

export class ApiResponseError extends Error {
  constructor(public readonly status:number, message:string){super(message);this.name="ApiResponseError";}
}

async function get<T>(path: string, noStore = false, signal?:AbortSignal): Promise<T> {
  const r = await fetch(path, { ...(noStore ? {cache:"no-store" as const} : {}), ...(signal ? {signal} : {}) });
  if (!r.ok) throw new ApiResponseError(r.status, `${r.status} ${r.statusText} — ${path}`);
  return r.json() as Promise<T>;
}

async function put<T>(path: string, body: unknown): Promise<T> {
  const r = await fetch(path, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) throw new ApiResponseError(r.status, `${r.status} ${r.statusText} — ${path}`);
  return r.json() as Promise<T>;
}

function reviewUrl(stem: string, clip: string, variant: string) {
  return `/api/reviews/${encodeURIComponent(stem)}/${encodeURIComponent(clip)}?variant=${encodeURIComponent(variant)}`;
}

function comparisonUrl(stem: string, clip: string, left: string, right: string) {
  return `/api/comparisons/${encodeURIComponent(stem)}/${encodeURIComponent(clip)}?${new URLSearchParams({left, right})}`;
}

export const api = {
  localIntake: () => get<LocalIntakeView>("/api/local-intake",true),
  localLibrary: async (requestId?:string):Promise<LocalIntakeView[]|null> => {
    try{return await get<LocalIntakeView[]>("/api/local-library"+(requestId===undefined?"":"?"+new URLSearchParams({request_id:requestId})),true);}
    catch(e){if(e instanceof ApiResponseError&&e.status===404&&requestId===undefined)return null;throw e;}
  },
  localAnalysis: () => get<LocalAnalysisView>("/api/local-analysis",true),
  startLocalAnalysis: (body:LocalAnalysisStart) => put<LocalAnalysisView>("/api/local-analysis",body),
  admitLocalFile: async (file:File, requestId:string, signal:AbortSignal):Promise<LocalIntakeView> => {
    const response=await fetch("/api/local-intake?"+new URLSearchParams({name:file.name,request_id:requestId}),
      {method:"PUT",headers:{"Content-Type":"application/octet-stream"},body:file,signal});
    if(!response.ok)throw new ApiResponseError(response.status,"local intake rejected");
    return response.json();
  },
  comparison: (stem: string, clip: string, left: string, right: string) =>
    get<ComparisonState>(comparisonUrl(stem, clip, left, right), true),
  saveComparison: (stem: string, clip: string, left: string, right: string, body: ComparisonInput) =>
    put<ComparisonState>(comparisonUrl(stem, clip, left, right), body),
  clipPlan: (stem: string, clip: string) => get<ClipPlanView>(`/api/clip-plan/${encodeURIComponent(stem)}/${encodeURIComponent(clip)}`, true),
  syntheticCut: (signal?:AbortSignal) => get<CutDemoView>("/api/synthetic-cut",true,signal),
  saveSyntheticCut: (body:CutCommand) => put<CutDemoView>("/api/synthetic-cut",body),
  previewGraphic: (state:CutDemoView, graphic:number[]) => get<CutPreview>(
    "/api/synthetic-cut/graphic-preview?"+new URLSearchParams({
      base_revision:String(state.revision),base_plan_sha256:state.plan_sha256,
      clip_uid:state.clip_uid,graphic:graphic.join(",")}),true),
  previewStyle: (state:CutDemoView, style:string) => get<CutPreview>(
    "/api/synthetic-cut/style-preview?"+new URLSearchParams({base_revision:String(state.revision),base_plan_sha256:state.plan_sha256,clip_uid:state.clip_uid,style}),true),
  previewSubtitle: (state:CutDemoView, number:number, replacement:string) => get<CutPreview>(
    "/api/synthetic-cut/subtitle-preview?"+new URLSearchParams({base_revision:String(state.revision),base_plan_sha256:state.plan_sha256,clip_uid:state.clip_uid,number:String(number),replacement}),true),
  syntheticWhole: () => get<WholeView>("/api/synthetic-whole",true),
  saveSyntheticWhole: (body:WholeCommand) => put<WholeView>("/api/synthetic-whole",body),
  autocutProposal: () => get<AutocutProposal>("/api/autocut-proposal",true),
  acceptAutocutProposal: (body:AutocutSelection) => put<RegisteredEditorView>("/api/autocut-proposal",body),
  registeredBatch: () => get<BatchMemberView[]>("/api/registered-batch",true),
  commandRegisteredBatch: (body:ExportCommand[]) => put<BatchMemberView[]>("/api/registered-batch",body),
  registeredExport: () => get<ExportView>("/api/registered-export",true),
  commandRegisteredExport: (body:ExportCommand) => put<ExportView>("/api/registered-export",body),
  registeredEditor: (uid?:string) => get<RegisteredEditorView>("/api/registered-editor"+(uid===undefined?"":"?"+new URLSearchParams({clip_uid:uid})),true),
  editTimeline: (body: TimelineCommand) => put<RegisteredEditorView>("/api/registered-editor/timeline",body),
  editRegistered: (body: DemoCommand) => put<RegisteredEditorView>("/api/registered-editor",body),
  syntheticEditor: () => get<DemoEditorView>("/api/synthetic-editor",true),
  editSynthetic: (body: DemoCommand) => put<DemoEditorView>("/api/synthetic-editor",body),
  health: () => get<HealthResponse>("/api/health"),
  jobs: () => get<JobInventory>("/api/jobs", true),
  jobCommand: (id: string, command: JobCommand) => put<SyntheticJob>("/api/jobs/" + encodeURIComponent(id), command),
  renderTargets: () => get<RenderInventory>("/api/render-targets", true),
  moduleSettings: (draft: ModuleDraft = {}) => {
    const q = new URLSearchParams();
    for (const [key, value] of Object.entries(draft)) if (value !== undefined) q.set(key, value);
    return get<ModuleSettingsView>("/api/module-settings" + (q.size ? "?" + q : ""), true);
  },
  pipelineSettings: (clips?: number, profile?: RenderProfile) => {
    const q = new URLSearchParams();
    if (clips !== undefined) q.set("clips", String(clips));
    if (profile !== undefined) q.set("profile", profile);
    return get<PipelineSettings>("/api/pipeline-settings" + (q.size ? "?" + q : ""), true);
  },
  sources: () => get<SourceItem[]>("/api/sources"),
  projects: () => get<ProjectItem[]>("/api/projects"),
  renameSource: (stem: string, displayName: string | null) =>
    put<SourceMetaOut>(`/api/sources/${encodeURIComponent(stem)}/meta`, { display_name: displayName }),
  clips: (stem: string) => get<ClipItem[]>(`/api/sources/${encodeURIComponent(stem)}/clips`),
  thumbUrl: (stem: string, clip: string, variant = "") =>
    `/api/thumb/${encodeURIComponent(stem)}/${encodeURIComponent(clip)}${variant ? `?variant=${encodeURIComponent(variant)}` : ""}`,
  review: (stem: string, clip: string, variant: string) =>
    get<ReviewState>(reviewUrl(stem, clip, variant), true),
  saveReview: (stem: string, clip: string, variant: string, body: ReviewInput) =>
    put<ReviewState>(reviewUrl(stem, clip, variant), body),
  mediaUrl: (stem: string, clip: string, variant = "", artifact?: string) => {
    const params = new URLSearchParams();
    if (variant) params.set("variant", variant);
    if (artifact) params.set("artifact", artifact);
    const query = params.toString();
    return `/api/media/${encodeURIComponent(stem)}/${encodeURIComponent(clip)}${query ? "?" + query : ""}`;
  },
};

/** Exact project scope, captured by the mounted view; never a global active video. */
export type SourceScope=Readonly<{source_id:string;source_sha256:string}>;
export function scopedUrl(path:string,scope?:SourceScope):string{
  if(!scope)return path;
  if(!/^local-[0-9a-f]{32}$/.test(scope.source_id)||!/^[0-9a-f]{64}$/.test(scope.source_sha256))
    throw Error("invalid library source scope");
  return path+(path.includes("?")?"&":"?")+new URLSearchParams(scope);
}
export function scopedKey(key:readonly string[],scope?:SourceScope):readonly string[]{
  return scope?[...key,"library",scope.source_id,scope.source_sha256]:key;
}
/** Legacy callers continue using api; scoped screens cannot accidentally fall back. */
export function sourceOperations(scope?:SourceScope){
  if(!scope)return api;
  return {
    localAnalysis:()=>get<LocalAnalysisView>(scopedUrl("/api/local-analysis",scope),true),
    startLocalAnalysis:(body:LocalAnalysisStart)=>put<LocalAnalysisView>(scopedUrl("/api/local-analysis",scope),body),
    autocutProposal:()=>get<AutocutProposal>(scopedUrl("/api/autocut-proposal",scope),true),
    acceptAutocutProposal:(body:AutocutSelection)=>put<RegisteredEditorView>(scopedUrl("/api/autocut-proposal",scope),body),
    registeredEditor:(uid?:string)=>get<RegisteredEditorView>(scopedUrl("/api/registered-editor"+(uid===undefined?"":"?"+new URLSearchParams({clip_uid:uid})),scope),true),
    editTimeline:(body:TimelineCommand)=>put<RegisteredEditorView>(scopedUrl("/api/registered-editor/timeline",scope),body),
    editRegistered:(body:DemoCommand)=>put<RegisteredEditorView>(scopedUrl("/api/registered-editor",scope),body),
    registeredExport:()=>get<ExportView>(scopedUrl("/api/registered-export",scope),true),
    commandRegisteredExport:(body:ExportCommand)=>put<ExportView>(scopedUrl("/api/registered-export",scope),body),
    registeredBatch:()=>get<BatchMemberView[]>(scopedUrl("/api/registered-batch",scope),true),
    commandRegisteredBatch:(body:ExportCommand[])=>put<BatchMemberView[]>(scopedUrl("/api/registered-batch",scope),body),
  };
}
