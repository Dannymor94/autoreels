// One targeted layout/navigation smoke, not media playback or real device acceptance.
// The browser tool is installed in runner.temp; no app dependency or lockfile change.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.ARL_PLAYWRIGHT || "playwright");
const base = "http://127.0.0.1:4173";
const stem = "DEMO";
const name = "Синтетический проект " + "длинноеНазвание".repeat(7);
const source = {stem, display_name: name, clip_count: 2, variant_names: ["_gate/variant_b"], poster_clip: "r01", poster_variant: ""};
const pending = {stem: "PENDING", display_name: "Новый исходник", clip_count: 0, variant_names: [], poster_clip: null, poster_variant: "", status: "unprocessed", detail: "input_present", can_review: false};
const projects = [{...source, status: "ready", detail: "render_present", can_review: true}, pending];
const clip = (id, variant = "") => ({clip: id, variant, size_bytes: 100, has_render_json: false, fingerprint: null, duration_s: 30, title: "Заголовок", caption: "Синтетический текст"});
const clips = [clip("r01"), clip("r01", "_gate/variant_b"), clip("r02")];
// 32x48 black synthetic H.264, two frames; generated with ffmpeg lavfi locally.
// No owner media and no new runtime asset.
const fixture = Buffer.from("AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAMxbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAA+gAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAlx0cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAA+gAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAACAAAAAwAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAPoAAAAAAABAAAAAAHUbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAABAAAAAQABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABf21pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAT9zdGJsAAAAv3N0c2QAAAAAAAAAAQAAAK9hdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAACAAMABIAAAASAAAAAAAAAABFUxhdmM2MS4xOS4xMDEgbGlieDI2NAAAAAAAAAAAAAAAGP//AAAANWF2Y0MBZAAK/+EAGGdkAAqs2UnsBEAAAAMAQAAAAwEDxIllgAEABmjr48siwP34+AAAAAAQcGFzcAAAAAEAAAABAAAAFGJ0cnQAAAAAAAABSAAAAAAAAAAYc3R0cwAAAAAAAAABAAAAAgAAIAAAAAAUc3RzcwAAAAAAAAABAAAAAQAAABxzdHNjAAAAAAAAAAEAAAABAAAAAgAAAAEAAAAcc3RzegAAAAAAAAAAAAAAAgAAABwAAAANAAAAFHN0Y28AAAAAAAAAAQAAA2EAAABhdWR0YQAAAFltZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAACxpbHN0AAAAJKl0b28AAAAcZGF0YQAAAAEAAAAATGF2ZjYxLjcuMTAzAAAACGZyZWUAAAAxbWRhdAAAABhliIQAFP/+98dPwKbq3CLLnEkAf2UdKeEAAAAJQZohbEEv/rVY", "base64");

async function captureV2(page,name){
  const dir=process.env.ARL_V2_SCREENSHOTS;
  if(!dir)return;
  const fs=require("node:fs"),path=require("node:path");
  fs.mkdirSync(dir,{recursive:true});
  await page.screenshot({path:path.join(dir,name+".png"),fullPage:true,animations:"disabled"});
}
async function layout(page, label) {
  const size = await page.evaluate(() => ({width: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth}));
  assert.ok(size.scroll <= size.width + 1, label + ": page overflow " + JSON.stringify(size));
}
async function mock(page, mode = "normal") {
  const reviews = new Map();
  const comparisons = new Map();
  const jobs = new Map();
  let lostBatchReply=false;
  let lostBatchId=null;
  let cutRevision=0,cutRemoved=[],cutHistory=[],cutSha="a".repeat(64),cutTokens=null,cutStyle=null;
  let wholeRevision=0,wholeRemoved=[];
  let editor = {enabled:mode==="normal",revision:0,plan_sha256:"a".repeat(64),clip_uid:"b".repeat(64),
    words:[{index:0,word:"Превет",start:0.1,end:0.8},{index:1,word:"друзья!",start:1,end:2}],
    history:[],undo:null,redo:null};
  await page.route("**/api/**", async route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    if(path==="/api/synthetic-whole"){
      const rows=["Сегодня мы поговорим о внимании.","Сегодня мы поговорим о внимании!","Я хочу вам рассказать...","Я хочу вам рассказать одну историю.","Эту мысль важно сохранить."].map((text,i)=>({number:i+1,text,start_ms:i*4000+200,end_ms:i*4000+2550}));
      const full={removed:[],order:[1,2,3,4,5],duration:20,plan_sha256:"a".repeat(64),windows:[{source_start:0,source_end:20,output_start:0,output_end:20}]};
      const one={removed:[2],order:[1,3,4,5],duration:16,plan_sha256:"b".repeat(64),windows:[{source_start:0,source_end:4,output_start:0,output_end:4},{source_start:8,source_end:20,output_start:4,output_end:16}]};
      const plans=[full,one];
      const current=()=>wholeRemoved.length?one:full;
      if(method==="PUT"){
        const input=route.request().postDataJSON();
        assert.equal(input.base_revision,wholeRevision);
        assert.equal(input.base_plan_sha256,current().plan_sha256);
        assert.equal(input.clip_uid,"c".repeat(64));
        const target=plans.find(p=>JSON.stringify(p.removed)===JSON.stringify(input.removed));
        assert.equal(input.candidate_plan_sha256,target.plan_sha256);
        wholeRemoved=target.removed;wholeRevision++;
      }
      return route.fulfill({json:{enabled:mode==="normal",review:{source_duration_ms:20000,review_sha256:"d".repeat(64),sentences:rows,candidates:[]},revision:wholeRevision,plan_sha256:current().plan_sha256,clip_uid:"c".repeat(64),current_removed:wholeRemoved,plans,undo:wholeRemoved.length?full:null,redo:!wholeRemoved.length&&wholeRevision?one:null}});
    }
    if(path==="/api/synthetic-cut"||path==="/api/synthetic-cut/graphic-preview"||path==="/api/synthetic-cut/subtitle-preview"||path==="/api/synthetic-cut/style-preview"){
      const baseline={removed:[],order:[1,2,3],duration:3,plan_sha256:"a".repeat(64),windows:[{source_start:0,source_end:3,output_start:0,output_end:3}]};
      const candidate={removed:[2],order:[1,3],duration:1.8,plan_sha256:"b".repeat(64),windows:[{source_start:0,source_end:0.9,output_start:0,output_end:0.9},{source_start:2.1,source_end:3,output_start:0.9,output_end:1.8}]};
      const permutation=(order,hash)=>({removed:[],order,duration:3,plan_sha256:hash.repeat(64),
        windows:order.map((n,i)=>({source_start:n-1,source_end:n,output_start:i,output_end:i+1}))});
      const trimmed={...baseline,trim:[0,2,2850],duration:2.85,plan_sha256:"f".repeat(64),
        windows:[{source_start:0,source_end:2.85,output_start:0,output_end:2.85}]};
      const rated={...baseline,rates:[50],duration:6,plan_sha256:"9".repeat(64),
        windows:[{source_start:0,source_end:3,output_start:0,output_end:6}]};
      const framed={...baseline,crop:[18,30,60,100],plan_sha256:"8".repeat(64)};
      const scored={...baseline,music:[1,20,1,1],plan_sha256:"6".repeat(64)};
      const quieter={...baseline,music:[1,10,1,1],plan_sha256:"7".repeat(64)};
      const reordered=permutation([1,3,2],"d");
      const dipped={...reordered,dip_ms:200,plan_sha256:"5".repeat(64)};
      const graphic={...reordered,graphic:[10,10,20,20,0,500,1],plan_sha256:"4".repeat(64)};
      const image={...reordered,graphic:[10,10,25,25,0,500,3],plan_sha256:"3".repeat(64)};
      const broll={...reordered,graphic:[10,10,25,25,0,1000,4],plan_sha256:"2".repeat(64)};
      const custom={...broll,graphic:[23,10,25,25,0,1000,4],plan_sha256:"1".repeat(64)};
      const stack={...graphic,graphic:[...graphic.graphic,20,10,20,20,0,500,2],plan_sha256:"0".repeat(64)};
      const mixed={...stack,graphic:[...stack.graphic,10,10,25,25,0,500,3],plan_sha256:"12".repeat(32)};
      const allMedia={...mixed,graphic:[...mixed.graphic,10,10,25,25,0,1000,4],plan_sha256:"13".repeat(32)};
      const motion={...allMedia,graphic:[1000,...allMedia.graphic.slice(0,7),100,100,...allMedia.graphic.slice(7,14),100,100,...allMedia.graphic.slice(14,21),60,10,...allMedia.graphic.slice(21),100,100],plan_sha256:"14".repeat(32)};
      const smooth={...motion,graphic:[1001,...motion.graphic.slice(1,10),0,...motion.graphic.slice(10,19),0,...motion.graphic.slice(19,28),1,...motion.graphic.slice(28),0],plan_sha256:"15".repeat(32)};
      const scaled={...smooth,graphic:[1002,...smooth.graphic.slice(1,11),100,...smooth.graphic.slice(11,21),100,...smooth.graphic.slice(21,31),150,...smooth.graphic.slice(31),100],plan_sha256:"16".repeat(32)};
      const plans=[baseline,candidate,reordered,permutation([3,1,2],"e"),trimmed,rated,framed,scored,quieter,dipped,graphic,image,broll,custom,stack,mixed,allMedia,motion,smooth,scaled];
      assert.equal(new Set(plans.map(p=>p.plan_sha256)).size,plans.length,"mock plan digests must be distinct");
      const originalTokens=["Начало.","Лишнее.","Продолжение."];
      const withTokens=(p,tokens,style=cutStyle)=>tokens||style?{...p,subtitle_tokens:tokens,subtitle_style:style,plan_sha256:require("node:crypto").createHash("sha256").update(p.plan_sha256+JSON.stringify([tokens,style])).digest("hex")}:p;
      if(path.endsWith("/style-preview")){
        assert.equal(url.searchParams.get("base_revision"),String(cutRevision));assert.equal(url.searchParams.get("base_plan_sha256"),cutSha);assert.equal(url.searchParams.get("clip_uid"),"c".repeat(64));
        const active=plans.find(p=>withTokens(p,cutTokens).plan_sha256===cutSha);assert.ok(active);
        const rawStyle=url.searchParams.get("style");
        const style=["default","classic","accent","minimal"].includes(rawStyle)?rawStyle:JSON.parse(rawStyle);
        return route.fulfill({json:withTokens(active,cutTokens,style==="default"?null:style)});
      }
      if(path.endsWith("/subtitle-preview")){
        assert.equal(url.searchParams.get("base_revision"),String(cutRevision));assert.equal(url.searchParams.get("base_plan_sha256"),cutSha);assert.equal(url.searchParams.get("clip_uid"),"c".repeat(64));
        const active=plans.find(p=>withTokens(p,cutTokens).plan_sha256===cutSha);assert.ok(active);
        const number=Number(url.searchParams.get("number")),tokens=[...(cutTokens??originalTokens)];assert.ok(active.order.includes(number));
        tokens[number-1]=url.searchParams.get("replacement");
        return route.fulfill({json:withTokens(active,JSON.stringify(tokens)===JSON.stringify(originalTokens)?null:tokens)});
      }
      if(path.endsWith("/graphic-preview")){
        assert.equal(url.searchParams.get("base_revision"),String(cutRevision));
        assert.equal(url.searchParams.get("base_plan_sha256"),cutSha);
        assert.equal(url.searchParams.get("clip_uid"),"c".repeat(64));
        const result=[custom,stack,mixed,allMedia,image,broll,motion,smooth,scaled].find(p=>p.graphic.join(",")===url.searchParams.get("graphic"));
        assert.ok(result,"mock layer candidate not available");
        return route.fulfill({json:withTokens(result,cutTokens)});
      }
      if(method==="PUT"){
        const input=route.request().postDataJSON();
        assert.equal(input.base_revision,cutRevision);
        assert.equal(input.base_plan_sha256,cutSha);
        assert.equal(input.clip_uid,"c".repeat(64));
        const order=input.order??[1,2,3].filter(n=>!input.removed.includes(n));
        const target=plans.find(p=>JSON.stringify(p.removed)===JSON.stringify(input.removed)&&JSON.stringify(p.order)===JSON.stringify(order)&&JSON.stringify(p.trim??null)===JSON.stringify(input.trim??null)&&JSON.stringify(p.rates??null)===JSON.stringify(input.rates??null)&&JSON.stringify(p.crop??null)===JSON.stringify(input.crop??null)&&JSON.stringify(p.music??null)===JSON.stringify(input.music??null)&&(p.dip_ms??null)===(input.dip_ms??null)&&JSON.stringify(p.graphic??null)===JSON.stringify(input.graphic??null));
        assert.ok(target,"mock candidate selection not available");
        const selected=withTokens(target,input.subtitle_tokens??null,input.subtitle_style??null);
        assert.equal(input.candidate_plan_sha256,selected.plan_sha256);
        cutRemoved=input.removed;cutSha=selected.plan_sha256;cutTokens=input.subtitle_tokens??null;cutStyle=input.subtitle_style??null;cutRevision++;
        cutHistory.unshift({revision:cutRevision,removed:cutRemoved,order:input.order??null,trim:input.trim??null,rates:input.rates??null,crop:input.crop??null,music:input.music??null,dip_ms:input.dip_ms??null,graphic:input.graphic??null,subtitle_tokens:cutTokens,subtitle_style:cutStyle,navigation:input.navigation??null,candidate_plan_sha256:cutSha});
      }
      return route.fulfill({json:{enabled:mode==="normal",source_duration:3,revision:cutRevision,clip_uid:"c".repeat(64),
        current_removed:cutRemoved,history:cutHistory,plan_sha256:cutSha,initial_plan_sha256:baseline.plan_sha256,
        longform_review:mode==="normal"?{source_duration_ms:20000,review_sha256:"d".repeat(64),sentences:[{number:1,text:"Сегодня мы поговорим о внимании.",start_ms:200,end_ms:2550},{number:2,text:"Сегодня мы поговорим о внимании!",start_ms:4200,end_ms:6550},{number:3,text:"Я хочу вам рассказать...",start_ms:8200,end_ms:10050},{number:4,text:"Я хочу вам рассказать одну историю.",start_ms:12200,end_ms:15050}],candidates:[{earlier:1,later:2,kind:"exact_text",matched_tokens:5},{earlier:3,later:4,kind:"possible_restart",matched_tokens:4}]}:null,
        insert_options:[],
        visual_assets:mode==="normal"?[{number:3,label:"Generated two-color image",sha256:"664b7f0bb3086e05fdd5bc8d5ca72ab3880076ed46903d61f827d3ef54599fd1",format:"png",rights:"synthetic",rights_note:"Generated RGB test pattern; no external media"},{number:4,label:"Generated red then blue video",sha256:"56a6ad8e7171960b4bf1058b86590ea63289d1ceaefafbe564fc9ab95541c530",format:"mp4",rights:"synthetic",rights_note:"Generated solid-color frames; no external media"}]:[],
        soundtracks:mode==="normal"?[{number:1,label:"Tone A",sha256:"bc3958b6f5909418997f946676bb9212c473038d732790540f3f150c8e3113d9",format:"wav",rights:"synthetic",rights_note:"Generated triangle wave, 250 Hz"},{number:2,label:"Tone B",sha256:"2fb760b6b863eb3f0b8a575e72750c99705e1d1143c89308760c6ba8060fee1f",format:"wav",rights:"synthetic",rights_note:"Generated triangle wave, 400 Hz"}]:[],
        sentences:[{number:1,text:"Начало.",start:0.2,end:0.8},{number:2,text:"Лишнее.",start:1.2,end:1.8},{number:3,text:"Продолжение.",start:2.2,end:2.8}],
        plans:plans.map(p=>withTokens(p,cutTokens)),...(cutTokens?{sentences:cutTokens.map((text,i)=>({number:i+1,text,start:i+0.2,end:i+0.8}))}:{})}});

    }
    if (path === "/api/autocut-proposal") return route.fulfill({status:404,json:{detail:"disabled"}});
    if (path === "/api/registered-editor") return route.fulfill({json:{enabled:false,revision:0,plan_sha256:"",clip_uid:"",words:[],history:[],undo:null,redo:null,plan:null,word_indices:[],removable_windows:[],can_undo:false,can_redo:false,operations:[],project_id:"",clips:[],undo_clip_uid:null,redo_clip_uid:null,undo_label:null,redo_label:null}});
    if (path === "/api/synthetic-editor") {
      if(method==="PUT") {
        const input=route.request().postDataJSON();
        assert.equal(input.base_revision,editor.revision);
        assert.equal(input.base_plan_sha256,editor.plan_sha256);
        assert.equal(input.expected_text,editor.words[input.word_index].word);
        const event={revision:editor.revision+1,action:input.action,word_index:input.word_index,before:input.expected_text,after:input.replacement};
        editor={...editor,revision:event.revision,plan_sha256:String(event.revision).repeat(64),
          words:editor.words.map(w=>w.index===input.word_index?{...w,word:input.replacement}:w),
          history:[event,...editor.history],
          undo:input.action==="undo"?null:input.action==="redo"?editor.redo:event,
          redo:input.action==="undo"?editor.undo:null};
      }
      return route.fulfill({json:editor});
    }
    if (path === "/api/jobs") return route.fulfill({json:{enabled:true,jobs:[...jobs.values()]}});
    if (path.startsWith("/api/jobs/") && method === "PUT") {
      const job_id=path.split("/").pop(), input=route.request().postDataJSON();
      if(input.action==="create") {
        assert.equal(input.target_kind,"mobile");
        if(!jobs.has(job_id)) jobs.set(job_id,{job_id,target_kind:input.target_kind,outcome:input.outcome,status:"queued",stage:"queued",progress:0,revision:0});
        if(input.outcome==="failed"&&!lostBatchReply&&jobs.size===3){
          lostBatchReply=true;lostBatchId=job_id;
          return route.fulfill({status:503,json:{detail:"synthetic lost reply"}});
        }
        if(lostBatchId){assert.equal(job_id,lostBatchId);lostBatchId=null;}
      } else {
        const job=jobs.get(job_id); Object.assign(job,{status:"cancelled",stage:"cancelled",revision:job.revision+1});
      }
      return route.fulfill({json:jobs.get(job_id)});
    }
    if (path.startsWith("/api/comparisons/")) {
      const pair = [url.searchParams.get("left"), url.searchParams.get("right")].sort();
      const left_variant = pair[0], right_variant = pair[1];
      const key = path + JSON.stringify(pair);
      const state = comparisons.get(key) || {left_variant, right_variant, left_sha256: "a".repeat(64), right_sha256: "b".repeat(64), current: null, history: []};
      if (method === "PUT") {
        const input = route.request().postDataJSON();
        const {base_revision, ...event} = input;
        state.current = {...event,left_variant,right_variant,created_at:"2026-11-26T20:00:00Z"};
        state.history.unshift(state.current);
        comparisons.set(key,state);
      }
      return route.fulfill({json:state});
    }
    if (path.startsWith("/api/reviews/")) {
      const variant = url.searchParams.get("variant") || "";
      const artifact_sha256 = (variant ? "b" : "a").repeat(64);
      const key = path + variant;
      const state = reviews.get(key) || {artifact_sha256, current: null, history: [], legacy: []};
      if (method === "PUT") {
        const input = route.request().postDataJSON();
        assert.equal(input.artifact_sha256, artifact_sha256);
        assert.equal(input.base_revision, state.current?.request_id ?? null);
        const {base_revision, ...event} = input;
        state.current = {...event, created_at: "2026-11-26T20:00:00Z"};
        state.history.unshift(state.current);
        reviews.set(key, state);
      } else assert.equal(method, "GET");
      return route.fulfill({json: state});
    }
    if (method !== "GET") throw new Error("Unexpected write: " + path);
    if (path.startsWith("/api/media/")) {
      const range = route.request().headers().range;
      const match = range && /^bytes=(\d+)-(\d*)$/.exec(range);
      if (match) {
        const start = Number(match[1]);
        const end = match[2] ? Math.min(Number(match[2]), fixture.length - 1) : fixture.length - 1;
        if (start > end) return route.fulfill({status:416,headers:{"Content-Range":"bytes */"+fixture.length}});
        return route.fulfill({status:206,contentType:"video/mp4",body:fixture.subarray(start,end+1),headers:{"Accept-Ranges":"bytes","Content-Range":"bytes "+start+"-"+end+"/"+fixture.length}});
      }
      return route.fulfill({status:200,contentType:"video/mp4",body:fixture,headers:{"Accept-Ranges":"bytes"}});
    }
    if (["/api/clip-plan/DEMO/r01","/api/clip-plan/DEMO/r02"].includes(path)) return route.fulfill({json:{
      revision_sha256:"d".repeat(64),recorded_source_id:"full:"+"a".repeat(64),clip_ref:(path.endsWith("r01")?"e":"f").repeat(64),speed:1,planned_duration_s:3,
      windows:[{index:0,kind:"hook",source_start:5,source_end:6,plan_start:0,plan_end:1},{index:1,kind:"body",source_start:5,source_end:7,plan_start:1,plan_end:3}],
      words:[{occurrence_id:"a",window_index:0,word:"Привет",source_start:5.2,source_end:5.5,plan_start:0.2,plan_end:0.5},{occurrence_id:"b",window_index:1,word:"Привет",source_start:5.2,source_end:5.5,plan_start:1.2,plan_end:1.5}]
    }});
    if (path === "/api/module-settings") {
      const names=["hook_rescue","filler_cut","two_shot","loudnorm","denoise","music"];
      const modules=names.map(module=>{
        const configured=module==="loudnorm", choice=url.searchParams.get(module);
        return {module,kind:module==="hook_rescue"?"automation":"output",configured,proposed:choice===null?configured:choice==="on",available:false};
      });
      const changed=modules.filter(m=>m.proposed!==m.configured).map(m=>m.module);
      const invalidates=[...(changed.includes("hook_rescue")?["proposals"]:[]),...(changed.includes("filler_cut")?["plan"]:[]),...(changed.some(n=>n!=="hook_rescue")?["render"]:[])];
      return route.fulfill({json:{schema_version:1,status:"configured",modules,invalidates,base_sha256:"d".repeat(64),apply_enabled:false}});
    }
    if (path === "/api/pipeline-settings") {
      const clips=url.searchParams.get("clips"), profile=url.searchParams.get("profile");
      return route.fulfill({json:{schema_version:1,analysis_status:"configured",render_status:"configured",
        analysis:{base_clips:5,clips_every_min:2,min_sec:25,target_sec:55,max_sec:90,configured_mode:"autocut",label_min_sec:30,label_max_sec:60},
        render:{width:1080,height:1920,profile:"h264",profiles:["h264","hevc"],role:"both",loudnorm_enabled:true,denoise_enabled:false,music_enabled:false},
        draft_clips:clips?Number(clips):null,draft_profile:profile,preview_status:clips||profile?"valid":"not_requested",execution_enabled:false}});
    }
    if (path === "/api/render-targets") return route.fulfill({json: {
      schema_version:1, modes:[{kind:"desktop",integration:"cli_adapter_pending"},{kind:"remote",integration:"cli_adapter_pending"},{kind:"mobile",integration:"device_spike_pending"}],
      targets:[],execution_enabled:false
    }});
    if (path === "/api/health") return route.fulfill({json: {status: "ok", root: "/synthetic", schema_version: 1}});
    if (path === "/api/sources" || path === "/api/projects") {
      if (mode === "error") return route.fulfill({status: 503, body: "Synthetic failure"});
      return route.fulfill({json: mode === "empty" ? [] : path === "/api/projects" ? projects : [source]});
    }
    if (path === "/api/sources/DEMO/clips") return route.fulfill({json: clips});
    return route.fulfill({status: 404, body: ""}); // media decoding is deliberately not tested
  });
}
async function main() {
  const browser = await chromium.launch({channel: "chrome", headless: true});
  try {
    for (const width of [360, 390, 430, 768, 1440]) {
      const ctx = await browser.newContext({viewport: {width, height: 850}, hasTouch: width < 701});
      try {
        const page = await ctx.newPage();
        const errors = [];
        page.on("pageerror", e => errors.push(e.message));
        await mock(page);
        await page.goto(base + "/#/");
        await page.locator(".source-row").first().waitFor();
        await captureV2(page,width+"-projects-dark");
        assert.equal(await page.getByRole("navigation",{name:"Разделы приложения"}).getByRole("button",{name:/Задания|Тестовая очередь/}).count(),0);
        assert.equal(await page.getByRole("button", {name: "Настройки",exact:true}).isDisabled(), false);
        if (width === 390) {
          const theme=page.getByLabel("Тема оформления");
          await theme.selectOption("light");assert.equal(await page.locator("html").getAttribute("data-theme"),"light");
          await captureV2(page,"390-projects-light");
          const titleBox=await page.locator(".project-name-text").first().evaluate(e=>({h:e.clientHeight,scroll:e.scrollHeight,line:parseFloat(getComputedStyle(e).lineHeight)}));
          assert.ok(titleBox.h<=titleBox.line*2+2&&titleBox.scroll>titleBox.h,"long project name visually clamped, full text retained");
          await page.reload();await page.locator(".source-row").first().waitFor();assert.equal(await theme.inputValue(),"light");
          await theme.selectOption("system");assert.equal(await page.locator("html").getAttribute("data-theme"),null);
          await theme.selectOption("dark");
          assert.equal(await page.getByRole("region",{name:"Демонстрационная нарезка предложений"}).count(),0);
          await page.getByLabel("Поиск",{exact:true}).fill("Новый исходник");
          await page.waitForFunction(()=>document.querySelectorAll(".source-row").length===1);
          await page.getByLabel("Поиск",{exact:true}).fill("");
          await page.getByRole("button",{name:"Фильтры",exact:true}).click();
          await page.getByLabel("Фильтр видео").selectOption("ready");
          await page.waitForFunction(()=>document.querySelectorAll(".source-row").length===1);
          await page.getByLabel("Фильтр видео").selectOption("all");
          await page.getByRole("button",{name:"Компактный список",exact:true}).click();
          assert.equal(await page.locator(".project-list-compact").count(),1);
          await page.reload();await page.locator(".project-list-compact").waitFor();
          await page.getByRole("button",{name:"Фильтры",exact:true}).click();
          await page.getByRole("button",{name:"Карточки",exact:true}).click();
          assert.equal(await page.locator(".project-list-compact").count(),0);
          {
          const wizardWrites=[];const observeWizard=req=>{if(!["GET","HEAD"].includes(req.method()))wizardWrites.push(req.url());};
          page.on("request",observeWizard);
          try{
            await page.getByRole("button",{name:"Добавить видео",exact:true}).click();
            const wizard=page.getByRole("region",{name:"Добавление видео"});
            await wizard.waitFor();
            assert.equal(await page.locator(".project-list").count(),0,"selection is a dedicated view");
            assert.equal(await page.getByRole("navigation",{name:"Разделы приложения"}).isVisible(),false,"mobile file view has no global navigation");
            await wizard.getByText("Пока доступен только просмотр файла. Обработка собственных видео ещё не подключена.",{exact:true}).waitFor();
            const choose=wizard.getByLabel("Выбрать видео",{exact:true});
            await choose.setInputFiles({name:"broken.mp4",mimeType:"video/mp4",buffer:Buffer.from("not video")});
            await wizard.getByRole("alert").waitFor();
            await wizard.getByText(/Сам файл не проверен/).waitFor();
            await choose.setInputFiles({name:"synthetic.mp4",mimeType:"video/mp4",buffer:fixture});
            await wizard.getByText("Предпросмотр доступен: 32×48 · 00:01",{exact:true}).waitFor();
            await wizard.getByText("Заменить видео",{exact:true}).waitFor();
            await wizard.getByText(/^Выбрано: synthetic\.mp4/).waitFor();
            const preview=wizard.locator("video");
            assert.ok(await preview.evaluate(v=>v.src.startsWith("blob:")&&v.videoWidth===32&&v.videoHeight===48));
            await captureV2(page,"390-wizard-video");
            assert.equal(await wizard.getByRole("button",{name:"Начать обработку",exact:true}).count(),0);
            assert.equal(await wizard.getByRole("radio").count(),0);
            await wizard.getByRole("button",{name:"Закрыть",exact:true}).click();
            await page.locator(".source-row").first().waitFor();
            // The editor uses exactly the same file view and returns to itself.
            await page.getByRole("button",{name:"Редактор",exact:true}).click();
            await page.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).waitFor();
            await page.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).click();
            await page.getByRole("button",{name:"Добавить видео",exact:true}).click();
            await page.waitForURL(/#\/add\/editor$/);
            await wizard.getByText("Видео ещё не выбрано.",{exact:true}).waitFor();
            await wizard.getByRole("button",{name:"Закрыть",exact:true}).click();
            await page.waitForURL(/#\/editor$/);
            await page.getByRole("button",{name:"К моим видео",exact:true}).click();
            await page.locator(".source-row").first().waitFor();
            await page.evaluate(()=>localStorage.removeItem("arl.mobileFocus"));
            assert.deepEqual(wizardWrites,[]);
          }finally{page.off("request",observeWizard);}
          }
          console.log("PASS V2 theme persistence, project search/filter, local wizard without writes");
          await page.getByRole("button",{name:"Открыть деморедактор",exact:true}).click();
          await page.waitForURL(/#\/editor$/);
          await page.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).waitFor();
          assert.equal(await page.getByRole("navigation",{name:"Разделы приложения"}).isVisible(),false);
          assert.equal(await page.locator("#editor-sheet").isVisible(),false);
          await captureV2(page,"390-editor-default-focus");
          await page.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).click();
          const textDemo=page.getByText("Текст · отдельная демонстрация",{exact:true});
          await textDemo.click();
          const demo=page.getByRole("region",{name:"Демонстрационный текстовый редактор"});
          await demo.locator("video").waitFor();
          await page.waitForFunction(()=>document.querySelector(".synthetic-editor .synthetic-preview-video")?.readyState>=1);
          await demo.getByRole("button",{name:"друзья!",exact:true}).click();
          await page.waitForFunction(()=>Math.abs(document.querySelector(".synthetic-editor .synthetic-preview-video")?.currentTime-1.02)<0.08);
          await demo.getByLabel("Текущий субтитр демо").getByText("друзья!",{exact:true}).waitFor();
          await demo.getByRole("button",{name:"Превет",exact:true}).click();
          await page.waitForFunction(()=>Math.abs(document.querySelector(".synthetic-editor .synthetic-preview-video")?.currentTime-0.12)<0.08);
          await demo.getByLabel("Исправить написание").fill("Привет");
          await demo.getByRole("button",{name:"Сохранить слово",exact:true}).click();
          await demo.getByRole("button",{name:"Привет",exact:true}).waitFor();
          await demo.getByLabel("Текущий субтитр демо").getByText("Привет",{exact:true}).waitFor();
          await demo.getByRole("button",{name:"Отменить правку",exact:true}).click();
          await demo.getByRole("button",{name:"Превет",exact:true}).waitFor();
          await demo.getByRole("button",{name:"Повторить правку",exact:true}).click();
          await demo.getByRole("button",{name:"Привет",exact:true}).waitFor();
          await page.reload();
          await textDemo.click();
          await demo.getByRole("button",{name:"Привет",exact:true}).waitFor();
          await demo.getByText("История правок (3)",{exact:true}).click();
          await demo.getByText("#3 · Повтор: Превет → Привет",{exact:true}).waitFor();
          await layout(page,"390 synthetic editor");
          console.log("PASS synthetic editor word seek, corrected cue, undo/redo, reload and history");
          await textDemo.click();
          const cut=page.getByRole("region",{name:"Демонстрационная нарезка предложений"});
          const tool=async name=>cut.getByRole("group",{name:"Инструменты монтажа"}).getByRole("button",{name,exact:true}).click();
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.readyState>=1);
          await tool("Монтаж");
          const timeline=cut.getByRole("region",{name:"Многодорожечный таймлайн"});
          const tlClock=timeline.locator(".timeline-clock");
          assert.equal(await timeline.locator("[data-track]").count(),5);
          const trackWidths=await timeline.locator("[data-track]").evaluateAll(rows=>rows.map(r=>r.getBoundingClientRect().width));
          assert.ok(trackWidths.every(w=>Math.abs(w-trackWidths[0])<0.5));
          await timeline.getByRole("button",{name:"Увеличить масштаб таймлайна",exact:true}).click();
          assert.equal(await tlClock.getAttribute("data-zoom"),"2");
          assert.equal(await timeline.getByRole("button",{name:/Выбрать фрагмент .* на таймлайне/}).count(),1);
          await timeline.getByRole("button",{name:"Уменьшить масштаб таймлайна",exact:true}).click();
          await timeline.getByRole("button",{name:"Выбрать фрагмент 1 на таймлайне",exact:true}).click();
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.currentTime<0.08);
          await captureV2(page,"390-editor-workbench");
          await page.evaluate(()=>window.scrollTo(0,0));
          if(process.env.ARL_V2_SCREENSHOTS)await page.screenshot({path:require("node:path").join(process.env.ARL_V2_SCREENSHOTS,"390-editor-viewport.png"),animations:"disabled"});
          const tabSizes=await cut.getByRole("group",{name:"Инструменты монтажа"}).getByRole("button").evaluateAll(bs=>bs.map(b=>b.getBoundingClientRect().height));
          assert.ok(tabSizes.every(h=>h>=44),"mobile tool buttons at least 44 px");
          await cut.getByRole("button",{name:"На 0,1 секунды вперёд",exact:true}).click();
          await page.waitForFunction(()=>Math.abs(document.querySelector(".cut-preview-video")?.currentTime-0.1)<0.04);
          await cut.getByRole("button",{name:"На 0,1 секунды назад",exact:true}).click();
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.currentTime<0.04);
          const ruler=timeline.getByRole("slider",{name:"Шкала выходного времени",exact:true});
          await ruler.press("ArrowRight");
          await page.waitForFunction(()=>Math.abs(document.querySelector(".cut-preview-video")?.currentTime-0.1)<0.04);
          await ruler.press("Home");
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.currentTime<0.04);
          const rb=await ruler.boundingBox();assert.ok(rb&&rb.width>0);
          await ruler.click({position:{x:rb.width/2,y:rb.height/2}});
          await page.waitForFunction(()=>Math.abs(document.querySelector(".cut-preview-video")?.currentTime-1.5)<0.1);
          await ruler.press("Home");
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.currentTime<0.04);
          console.log("PASS V2 shared output timeline, zoom, fragment selection, pointer and keyboard seek and fine step");
          const focusToggle=cut.getByRole("button",{name:"На весь экран",exact:true});
          await focusToggle.click();
          await cut.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).waitFor();
          const nonOverlap=async()=>{const stage=await cut.locator(".editor-stage").boundingBox(),inspector=await cut.locator(".editor-inspector").boundingBox();assert.ok(stage&&inspector&&stage.y+stage.height<=inspector.y+1,"stage and tools must not overlap");assert.ok(Math.abs(stage.width-inspector.width)<2,"full-width mobile panes");};
          await nonOverlap();
          assert.equal(await page.getByRole("navigation",{name:"Разделы приложения"}).isVisible(),false);
          assert.equal(await cut.locator("#editor-sheet").isVisible(),false);
          const gesture=timeline.getByRole("region",{name:"Дорожки выходного времени"});
          await gesture.scrollIntoViewIfNeeded();
          const gb=await gesture.boundingBox();assert.ok(gb&&gb.width>100);
          const cdpPinch=await ctx.newCDPSession(page);
          try{
            const x=gb.x+gb.width/2,y=gb.y+12;
            await cdpPinch.send("Input.dispatchTouchEvent",{type:"touchStart",touchPoints:[{x:x-20,y,id:1},{x:x+20,y,id:2}]});
            await cdpPinch.send("Input.dispatchTouchEvent",{type:"touchMove",touchPoints:[{x:x-45,y,id:1},{x:x+45,y,id:2}]});
            await cdpPinch.send("Input.dispatchTouchEvent",{type:"touchEnd",touchPoints:[]});
            await page.waitForFunction(()=>document.querySelector(".timeline-clock")?.getAttribute("data-zoom")==="2");
          }finally{await cdpPinch.detach();}
          await timeline.getByRole("button",{name:"Уменьшить масштаб таймлайна",exact:true}).click();
          await tool("Кадр");
          assert.equal(await cut.locator("#editor-sheet").isVisible(),true);
          await nonOverlap();
          if(process.env.ARL_V2_SCREENSHOTS)await page.screenshot({path:require("node:path").join(process.env.ARL_V2_SCREENSHOTS,"390-editor-focus-tools.png"),animations:"disabled"});
          await cut.getByRole("button",{name:"Свернуть инструменты",exact:true}).click();
          assert.equal(await cut.locator("#editor-sheet").isVisible(),false);
          if(process.env.ARL_V2_SCREENSHOTS)await page.screenshot({path:require("node:path").join(process.env.ARL_V2_SCREENSHOTS,"390-editor-focus.png"),animations:"disabled"});
          await cut.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).click();
          assert.equal(await page.getByRole("navigation",{name:"Разделы приложения"}).isVisible(),true);
          await tool("Монтаж");
          await cut.getByText("Ревизия нарезки: 0",{exact:true}).waitFor();
          console.log("PASS mobile focus mode, collapsible tools, two-finger zoom and same revision");
          const modeGroup=cut.getByRole("group",{name:"Режим монтажа"});
          const textToggle=cut.getByRole("button",{name:"Работа с текстом",exact:true});
          const transcript=cut.getByRole("region",{name:"Текст текущей нарезки"});
          const modeWrites=[];const modeObserve=req=>{if(!["GET","HEAD"].includes(req.method()))modeWrites.push(req.url());};
          page.on("request",modeObserve);
          try{
            await textToggle.click();
            assert.equal(await cut.locator("#editor-panel-cut").isVisible(),false);
            assert.equal(await transcript.isVisible(),true);
            await modeGroup.getByRole("button",{name:"Ручной монтаж",exact:true}).click();
            await transcript.getByRole("button",{name:"Перейти к фразе: Продолжение.",exact:true}).click();
            await page.waitForFunction(()=>Math.abs(document.querySelector(".cut-preview-video")?.currentTime-2.22)<0.05);
            await transcript.getByRole("button",{name:"Отметить удаление: Лишнее.",exact:true}).click();
            await modeGroup.getByRole("button",{name:"Автомонтаж",exact:true}).click();
            assert.equal(await transcript.getByRole("button",{name:"Снять удаление: Лишнее.",exact:true}).getAttribute("aria-pressed"),"true");
            await transcript.getByRole("button",{name:"Снять удаление: Лишнее.",exact:true}).click();
            await cut.getByRole("button",{name:"Сбросить несохранённый черновик",exact:true}).click();
            await captureV2(page,"390-editor-text-mode");
            await textToggle.click();
            assert.equal(await cut.locator("#editor-panel-cut").isVisible(),true);
            assert.equal(await transcript.isVisible(),false);
            await timeline.getByRole("button",{name:"Выбрать фрагмент 1 на таймлайне",exact:true}).click();
            await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.currentTime<0.04);
            assert.deepEqual(modeWrites,[]);
          }finally{page.off("request",modeObserve);}
          console.log("PASS independent mode and transcript seek, draft preserved, no writes");
          await cut.getByText("Длинное видео: пример поиска дублей",{exact:true}).click();
          await cut.getByText("Возможные повторы: 2",{exact:true}).waitFor();
          await cut.getByText("Повтор текста",{exact:true}).waitFor();
          await cut.getByText("Возможный повторный дубль",{exact:true}).waitFor();
          await cut.getByRole("checkbox",{name:"Убрать фразу 2",exact:true}).check();
          await cut.getByText("Длительность плана: 16.00 с",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Сохранить очистку видео",exact:true}).click();
          await cut.getByText("Ревизия целого видео: 1",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Отменить очистку",exact:true}).click();
          await cut.getByText("Ревизия целого видео: 2",{exact:true}).waitFor();
          assert.equal(await cut.getByRole("checkbox",{name:"Убрать фразу 2",exact:true}).isChecked(),false);
          await cut.getByText("Длинное видео: пример поиска дублей",{exact:true}).click();
          await cut.getByText("Ревизия нарезки: 0",{exact:true}).waitFor();
          await tool("Слои");
          await cut.getByText("Примерить своё изображение локально",{exact:true}).click();
          const localShelf=cut.getByRole("region",{name:"Локальная библиотека медиа"});
          const localPng=require("node:fs").readFileSync(require("node:path").join(__dirname,"../public/synthetic-graphic-image.png"));
          const localWrites=[];
          const onLocalWrite=req=>{if(!["GET","HEAD"].includes(req.method()))localWrites.push(req.url());};
          page.on("request",onLocalWrite);
          try{
            await localShelf.getByLabel("Выбрать локальные файлы",{exact:true}).setInputFiles({name:"test-image.png",mimeType:"image/png",buffer:localPng});
            await localShelf.getByRole("button",{name:"Примерить PNG test-image.png",exact:true}).click();
            const overlay=cut.getByTestId("local-image-overlay");
            await overlay.locator('canvas').waitFor();
            await page.waitForFunction(()=>document.querySelector('[data-testid="local-image-overlay"]')?.getAttribute("data-state")==="ready");
            assert.equal(await overlay.locator("canvas").evaluate(c=>c.width>0&&c.height>0),true);
            const scrubLocal=cut.getByRole("slider",{name:"Позиция монтажа",exact:true});
            await scrubLocal.fill("2");
            await overlay.waitFor({state:"hidden"});
            await scrubLocal.fill("0");
            await overlay.waitFor({state:"visible"});
            assert.deepEqual(localWrites,[]);
          }finally{page.off("request",onLocalWrite);}
          await tool("Монтаж");
          await cut.getByRole("button",{name:"Лишнее.",exact:true}).click();
          await cut.getByRole("button",{name:"Убрать выбранное",exact:true}).click();
          await cut.getByText("1.80 с · убрано 1.20 с",{exact:true}).waitFor();
          assert.equal(await cut.getByTestId("local-image-overlay").count(),0);
          console.log("PASS browser-local PNG trial, output clock, no upload, revision invalidation");
          await timeline.getByRole("button",{name:"Выбрать фрагмент 2 на таймлайне",exact:true}).click();
          await cut.getByText("Выбран фрагмент 2",{exact:true}).waitFor();
          await page.waitForFunction(()=>Math.abs(document.querySelector(".cut-preview-video")?.currentTime-2.1)<0.08);
          await timeline.getByRole("button",{name:"Выбрать фрагмент 1 на таймлайне",exact:true}).click();
          await textToggle.click();
          await transcript.getByRole("button",{name:"Вернуть вырезанную фразу: Лишнее.",exact:true}).waitFor();
          await transcript.getByRole("button",{name:"Перейти к фразе: Продолжение.",exact:true}).click();
          await page.waitForFunction(()=>Math.abs(document.querySelector(".cut-preview-video")?.currentTime-2.22)<0.05);
          await textToggle.click();
          await captureV2(page,"390-editor-trimmed");
          console.log("PASS V2 fragment selection maps retained output to source after cut");
          await cut.getByRole("button",{name:"Перейти к настройкам экспорта",exact:true}).click();
          const boundCut=page.getByRole("region",{name:"Выбранный демонстрационный монтаж"});
          await boundCut.getByText("Запрошена ревизия: 1",{exact:true}).waitFor();
          await boundCut.getByText("Ревизия подтверждена.",{exact:true}).waitFor();
          await page.getByRole("region",{name:"Качество экспорта"}).getByText("Тестовый MP4",{exact:true}).waitFor();
          assert.equal(await page.getByText("Модули автомонтажа",{exact:true}).count(),0);
          assert.equal(await page.getByRole("button",{name:"Проверить локальный H.264",exact:true}).count(),0);
          await page.getByRole("radio",{name:/Мой компьютер/}).check();
          assert.equal(await page.getByRole("region",{name:"Экспорт сохранённой тестовой нарезки"}).count(),0);
          await page.getByRole("radio",{name:/На телефоне/}).check();
          await captureV2(page,"390-contextual-export");
          console.log("PASS V2 contextual export: actual profile, explicit device, diagnostics separate");
          const exportCut=page.getByRole("region",{name:"Экспорт сохранённой тестовой нарезки"});
          // CI Chromium has H.264 support in the existing codec acceptance.
          await exportCut.getByRole("button",{name:"Сформировать MP4 этой ревизии",exact:true}).click();
          await exportCut.getByText("Тестовый MP4 сформирован.",{exact:true}).waitFor({timeout:30000});
          const [cutFile]=await Promise.all([page.waitForEvent("download"),exportCut.getByRole("link",{name:"Скачать MP4 этой ревизии",exact:true}).click()]);
          const cutFs=require("node:fs"),cutPath=require("node:path"),cutExec=require("node:child_process").execFileSync;
          const cutTemp=cutFs.mkdtempSync(cutPath.join(require("node:os").tmpdir(),"arl-saved-cut-"));
          try{
            const output=cutPath.join(cutTemp,"cut.mp4");await cutFile.saveAs(output);
            assert.equal(cutFile.suggestedFilename(),"autoreels-test-r1-bbbbbbbb.mp4");
            const info=JSON.parse(cutExec("ffprobe",["-v","error","-show_streams","-of","json",output],{encoding:"utf8"}));
            assert.equal(info.streams.length,1);const stream=info.streams[0];
            assert.equal(stream.codec_name,"h264");assert.equal(Number(stream.nb_frames),54);
            assert.equal(stream.width,96);assert.equal(stream.height,160);
            assert.ok(Math.abs(Number(stream.duration)-1.8)<0.001);
            cutExec("ffmpeg",["-v","error","-xerror","-i",output,"-f","null","-"]);
            const source=cutPath.join(__dirname,"../public/synthetic-editor-preview.mp4");
            const pixel=(file,t)=>cutExec("ffmpeg",["-v","error","-ss",String(t),"-i",file,"-frames:v","1","-vf","crop=32:32:32:48,scale=1:1","-pix_fmt","rgb24","-f","rawvideo","-threads","1","-"]);
            const distance=(a,b)=>{assert.equal(a.length,3);assert.equal(b.length,3);return Math.abs(a[0]-b[0])+Math.abs(a[1]-b[1])+Math.abs(a[2]-b[2]);};
            const first=pixel(source,0.3),middle=pixel(source,1.3),last=pixel(source,2.4);
            assert.ok(distance(first,middle)>80&&distance(last,middle)>80,"source fragments distinguishable");
            assert.ok(distance(pixel(output,0.3),first)<45,"first retained color");
            assert.ok(distance(pixel(output,1.2),last)<45,"last retained color");
            console.log("PASS saved cut retained source colors, omitted middle");
            console.log("PASS saved revision 1 local MP4, 54 decoded frames, 1.8s");
          }finally{cutFs.rmSync(cutTemp,{recursive:true,force:true});}
          const boundHash=new URL(page.url()).hash;
          assert.ok(boundHash.includes("demo_revision=1"));
          await page.reload();
          await boundCut.getByText("Ревизия подтверждена.",{exact:true}).waitFor();
          await page.evaluate(hash=>{location.hash=hash.replace("demo_revision=1","demo_revision=0");},boundHash);
          await boundCut.getByText("Ревизия недоступна или изменилась. Выберите монтаж заново в редакторе.",{exact:true}).waitFor();
          assert.equal(await page.getByRole("radio",{name:/На телефоне/}).count(),0,"stale revision cannot select a target");
          assert.equal(await exportCut.count(),0,"stale revision must not silently export latest");
          await boundCut.getByRole("button",{name:"Вернуться к монтажу",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 1",{exact:true}).waitFor();
          console.log("PASS editor to bound export, reload, stale revision refusal, return");
          await cut.getByRole("button",{name:"Смотреть нарезку",exact:true}).click();
          await page.waitForFunction(()=>{const v=document.querySelector(".cut-preview-video");return v && v.currentTime>=2.1 && v.currentTime<2.8;});
          await page.reload();
          await cut.getByText("Ревизия нарезки: 1",{exact:true}).waitFor();
          await cut.getByText("1.80 с · убрано 1.20 с",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Восстановить исходное",exact:true}).click();
          await cut.getByText("3.00 с · убрано 0.00 с",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.currentTime<0.08);
          await layout(page,"390 cut timeline");
          await tool("История");
          await cut.getByText("История нарезки (2)",{exact:true}).click();
          await cut.getByText("#2 · Исходное восстановлено",{exact:true}).waitFor();
          await tool("Монтаж");
          console.log("PASS synthetic sentence cut persistence, playback skip, restore, history and timeline");
          // A backward jump must follow output order, not source time.
          await cut.getByRole("button",{name:"Выше: Продолжение.",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 3",{exact:true}).waitFor();
          await cut.getByText("2. Продолжение.",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Выше: Продолжение.",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 4",{exact:true}).waitFor();
          await cut.getByText("1. Продолжение.",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("1. Продолжение.",{exact:true}).waitFor();
          await page.waitForFunction(()=>{const v=document.querySelector(".cut-preview-video");return v&&v.readyState>=1&&v.currentTime>1.8;});
          await cut.getByRole("button",{name:"Смотреть нарезку",exact:true}).click();
          await page.waitForFunction(()=>{const v=document.querySelector(".cut-preview-video");return v&&!v.paused&&v.currentTime<0.7;});
          await cut.getByRole("button",{name:"Восстановить исходное",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 5",{exact:true}).waitFor();
          await cut.getByText("1. Начало.",{exact:true}).waitFor();
          // Drag a sentence using the same pointer handle exposed to touch users.
          const handle=cut.getByRole("button",{name:"Перетащить Продолжение.",exact:true});
          const target=cut.locator('[data-reorder-number="1"]');
          await handle.scrollIntoViewIfNeeded();
          const hb=await handle.boundingBox(), tb=await target.boundingBox();
          assert.ok(hb&&tb);
          await page.mouse.move(hb.x+hb.width/2,hb.y+hb.height/2);
          await page.mouse.down();
          await page.mouse.move(tb.x+tb.width/2,tb.y+tb.height/2,{steps:5});
          await page.mouse.up();
          await cut.getByText("Ревизия нарезки: 6",{exact:true}).waitFor();
          await cut.getByText("1. Продолжение.",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Восстановить исходное",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 7",{exact:true}).waitFor();
          // Exercise the actual touch pointer path as well as a mouse.
          await handle.scrollIntoViewIfNeeded();
          const ht=await handle.boundingBox(), tt=await target.boundingBox();
          assert.ok(ht&&tt);
          const cdp=await ctx.newCDPSession(page);
          try {
            await cdp.send("Input.dispatchTouchEvent",{type:"touchStart",touchPoints:[{x:ht.x+ht.width/2,y:ht.y+ht.height/2}]});
            await cdp.send("Input.dispatchTouchEvent",{type:"touchMove",touchPoints:[{x:tt.x+tt.width/2,y:tt.y+tt.height/2}]});
            await cdp.send("Input.dispatchTouchEvent",{type:"touchEnd",touchPoints:[]});
          } finally {await cdp.detach();}
          await cut.getByText("Ревизия нарезки: 8",{exact:true}).waitFor();
          await cut.getByText("1. Продолжение.",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Восстановить исходное",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 9",{exact:true}).waitFor();
          await layout(page,"390 reorder timeline");
          console.log("PASS synthetic reorder arrows, mouse and touch drag, persisted order, backward preview and restore");
          const edge=cut.getByRole("combobox",{name:"Конец фрагмента 1",exact:true});
          await edge.selectOption("f".repeat(64));
          await cut.getByText("Ревизия нарезки: 10",{exact:true}).waitFor();
          await cut.getByText("2.85 с · убрано 0.15 с",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 10",{exact:true}).waitFor();
          assert.equal(await edge.inputValue(),"f".repeat(64));
          assert.equal(await cut.getByRole("button",{name:"Выше: Продолжение.",exact:true}).isDisabled(),true);
          await cut.getByRole("button",{name:"Сбросить изменение границы",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 11",{exact:true}).waitFor();
          await cut.getByText("3.00 с · убрано 0.00 с",{exact:true}).waitFor();
          await layout(page,"390 trim controls");
          console.log("PASS synthetic boundary control, reload, explicit reset and reorder guard");
          const rate=cut.getByRole("combobox",{name:"Скорость фрагмента 1",exact:true});
          await rate.selectOption("50");
          await cut.getByText("Ревизия нарезки: 12",{exact:true}).waitFor();
          await cut.getByText("6.00 с · скорость изменена",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 12",{exact:true}).waitFor();
          assert.equal(await rate.inputValue(),"50");
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.playbackRate===0.5);
          await cut.getByRole("button",{name:"Сбросить скорость",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 13",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.playbackRate===1);
          await layout(page,"390 speed controls");
          console.log("PASS synthetic speed control, reload, playbackRate and reset");
          await tool("Кадр");
          const framing=cut.getByRole("combobox",{name:"Кадрирование",exact:true});
          await cut.getByRole("group",{name:"Быстрые варианты кадра"}).getByRole("button",{name:"1,6×",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 14",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 14",{exact:true}).waitFor();
          assert.equal(await framing.inputValue(),"1");
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.style.width==="160%");
          await cut.getByRole("button",{name:"Отменить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 15",{exact:true}).waitFor();
          assert.equal(await framing.inputValue(),"0");
          await cut.getByRole("button",{name:"Повторить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 16",{exact:true}).waitFor();
          assert.equal(await framing.inputValue(),"1");
          await framing.selectOption("0");
          await cut.getByText("Ревизия нарезки: 17",{exact:true}).waitFor();
          assert.equal(await cut.getByRole("button",{name:"Повторить монтаж",exact:true}).isDisabled(),true);
          await layout(page,"390 framing and history");
          console.log("PASS synthetic framing preview, reload, undo and redo");
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Звук",exact:true}).click();
          const music=cut.getByRole("combobox",{name:"Фоновый звук",exact:true});
          assert.deepEqual(await music.locator("option").allTextContents(),["Без фонового звука","Tone A","Tone B"]);
          await cut.getByText("Библиотека звуков (2)",{exact:true}).click();
          await cut.getByText("Generated triangle wave, 250 Hz",{exact:true}).waitFor();
          await cut.getByText("Библиотека звуков (2)",{exact:true}).click();
          await music.selectOption("1");
          await cut.getByText("Ревизия нарезки: 18",{exact:true}).waitFor();
          await cut.getByRole("combobox",{name:"Громкость фона",exact:true}).selectOption("10");
          await cut.getByText("Ревизия нарезки: 19",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 19",{exact:true}).waitFor();
          assert.equal(await music.inputValue(),"1");
          assert.equal(await cut.getByRole("combobox",{name:"Громкость фона",exact:true}).inputValue(),"10");
          assert.equal(await cut.locator("audio").getAttribute("src"),"/synthetic-soundtrack-1.wav");
          await cut.getByRole("button",{name:"Смотреть нарезку",exact:true}).click();
          await page.waitForFunction(()=>{
            const a=document.querySelector(".synthetic-cut audio");
            const v=document.querySelector(".cut-preview-video");
            return a&&!a.paused&&v&&!v.paused&&a.loop&&a.volume>0.02&&a.volume<=0.1001;
          });
          await cut.getByRole("button",{name:"Пауза",exact:true}).click();
          await page.waitForFunction(()=>document.querySelector(".synthetic-cut audio")?.paused===true);
          await tool("MP4-тест");
          {
            const region=cut.getByRole("region",{name:"Экспорт сохранённой тестовой нарезки"});
            await region.getByRole("button",{name:"Сформировать MP4 этой ревизии",exact:true}).click();
            const result=region.getByText(/Тестовый MP4 сформирован\.|Нативный AAC-LC недоступен/);
            await result.waitFor({timeout:30000});
            if((await result.innerText()).includes("недоступен")){
              assert.equal(await region.getByRole("link",{name:"Скачать MP4 этой ревизии",exact:true}).count(),0);
              console.log("PASS soundtrack export: native AAC unsupported, no silent fallback");
            }else{
              const [download]=await Promise.all([page.waitForEvent("download"),region.getByRole("link",{name:"Скачать MP4 этой ревизии",exact:true}).click()]);
              const fs=require("node:fs"),path=require("node:path"),exec=require("node:child_process").execFileSync;
              const temp=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"arl-aac-"));
              try{
                const file=path.join(temp,"cut.mp4");await download.saveAs(file);
                const info=JSON.parse(exec("ffprobe",["-v","error","-show_streams","-of","json",file],{encoding:"utf8"}));
                const v=info.streams.find(s=>s.codec_type==="video"),a=info.streams.find(s=>s.codec_type==="audio");
                assert.equal(info.streams.length,2);assert.equal(a.codec_name,"aac");assert.equal(Number(a.sample_rate),48000);
                assert.ok(Math.abs(Number(a.duration)-Number(v.duration))<=0.022);
                const pcm=exec("ffmpeg",["-v","error","-xerror","-i",file,"-map","0:a:0","-f","s16le","-"],{maxBuffer:1024*1024});
                let energy=0,crossings=0,prev=0;
                for(let i=0;i<pcm.length;i+=2){const n=pcm.readInt16LE(i);energy+=n*n;if((n<0&&prev>=0)||(n>=0&&prev<0))crossings++;prev=n;}
                assert.ok(Math.sqrt(energy/(pcm.length/2))>3);
                assert.ok(Math.abs(crossings*48000/pcm.length-250)<60);
                console.log("PASS soundtrack export: decoded selected AAC and A/V duration");
              }finally{fs.rmSync(temp,{recursive:true,force:true});}
            }
          }
          await tool("Звук");
          await cut.getByRole("button",{name:"Отменить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 20",{exact:true}).waitFor();
          assert.equal(await cut.getByRole("combobox",{name:"Громкость фона",exact:true}).inputValue(),"20");
          await music.selectOption("0");
          await cut.getByText("Ревизия нарезки: 21",{exact:true}).waitFor();
          await layout(page,"390 music controls");
          console.log("PASS synthetic soundtrack selection, synchronized preview, pause, volume, reload, undo and removal");
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Текст",exact:true}).click();
          await transcript.getByRole("button",{name:"Переместить фразу выше: Продолжение.",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 22",{exact:true}).waitFor();
          const orderedText=await transcript.locator(".editor-text-seek strong").allTextContents();
          assert.deepEqual(orderedText,["Начало.","Продолжение.","Лишнее."]);
          console.log("PASS V2 reorder from current transcript, saved revision and output order");
          await textToggle.click();
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Стыки",exact:true}).click();
          const transition=cut.getByRole("combobox",{name:"Переход на стыках",exact:true});
          await cut.getByRole("group",{name:"Быстрые переходы"}).getByRole("button",{name:"200 мс",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 23",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 23",{exact:true}).waitFor();
          assert.equal(await transition.inputValue(),"200");
          const scrub=cut.getByRole("slider",{name:"Позиция монтажа",exact:true});
          await page.waitForFunction(()=>{const el=document.querySelector('.synthetic-cut input[type="range"]:not([aria-label])');return !!el&&!el.disabled;});
          await scrub.evaluate(el=>{
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(el,"1");
            el.dispatchEvent(new Event("input",{bubbles:true}));
            el.dispatchEvent(new Event("change",{bubbles:true}));
          });
          await page.waitForFunction(()=>Number(document.querySelector(".cut-dip-overlay")?.style.opacity)>0.9);
          async function checkEffectExport(revision,check){
            await tool("MP4-тест");
            const region=cut.getByRole("region",{name:"Экспорт сохранённой тестовой нарезки"});
            await region.getByRole("button",{name:"Сформировать MP4 этой ревизии",exact:true}).click();
            await region.getByText("Тестовый MP4 сформирован.",{exact:true}).waitFor({timeout:30000});
            const [download]=await Promise.all([page.waitForEvent("download"),region.getByRole("link",{name:"Скачать MP4 этой ревизии",exact:true}).click()]);
            const fs=require("node:fs"),path=require("node:path"),exec=require("node:child_process").execFileSync;
            const temp=fs.mkdtempSync(path.join(require("node:os").tmpdir(),"arl-effects-"));
            try{
              const output=path.join(temp,"cut.mp4");await download.saveAs(output);
              assert.ok(download.suggestedFilename().startsWith("autoreels-test-r"+revision+"-"));
              const info=JSON.parse(exec("ffprobe",["-v","error","-show_streams","-of","json",output],{encoding:"utf8"}));
              assert.equal(info.streams.length,1);assert.equal(Number(info.streams[0].nb_frames),90);
              const rgb=exec("ffmpeg",["-v","error","-xerror","-i",output,"-f","rawvideo","-pix_fmt","rgb24","-threads","1","-"],{maxBuffer:6*1024*1024});
              assert.equal(rgb.length,90*96*160*3);
              const pixel=(frame,x,y)=>{const i=((frame*160+y)*96+x)*3;return [...rgb.subarray(i,i+3)];};
              check(pixel);
            }finally{fs.rmSync(temp,{recursive:true,force:true});}
          }
          await checkEffectExport(23,pixel=>{
            const sum=p=>p.reduce((a,b)=>a+b,0);
            assert.ok(sum(pixel(29,48,80))<70,"dip near seam must be dark");
            assert.ok(sum(pixel(30,48,80))<70,"dip after seam must be dark");
            assert.ok(sum(pixel(20,48,80))>140,"unaffected frame");
          });
          console.log("PASS saved transition export, both sides of seam dark, unchanged duration");
          await cut.getByRole("button",{name:"Отменить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 24",{exact:true}).waitFor();
          await tool("Переходы");
          assert.equal(await transition.inputValue(),"0");
          await layout(page,"390 transition controls");
          console.log("PASS synthetic dip controls, preview, reload and undo");
          await tool("Слои");
          const graphic=cut.getByRole("combobox",{name:"Графический слой",exact:true});
          await graphic.selectOption("[10,10,20,20,0,500,1]");
          await cut.getByText("Ревизия нарезки: 25",{exact:true}).waitFor();
          await cut.locator(".cut-graphic-overlay").waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 25",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[10,10,20,20,0,500,1]");
          await cut.getByRole("button",{name:"Отменить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 26",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[]");
          await cut.getByRole("button",{name:"Повторить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 27",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[10,10,20,20,0,500,1]");
          await layout(page,"390 graphic controls");
          await graphic.selectOption("[10,10,25,25,0,500,3]");
          await cut.getByText("Ревизия нарезки: 28",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelector(".cut-graphic-overlay img")?.naturalWidth===36);
          await page.reload();
          await cut.getByText("Ревизия нарезки: 28",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[10,10,25,25,0,500,3]");
          await page.waitForFunction(()=>document.querySelector(".cut-graphic-overlay img")?.naturalWidth===36);

          await graphic.selectOption("[10,10,25,25,0,1000,4]");
          await cut.getByText("Ревизия нарезки: 29",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelector(".cut-graphic-overlay video")?.videoWidth===36);
          await page.reload();
          await cut.getByText("Ревизия нарезки: 29",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[10,10,25,25,0,1000,4]");
          await page.waitForFunction(()=>document.querySelector(".cut-graphic-overlay video")?.videoWidth===36);
          await cut.getByText("Точная настройка слоя",{exact:true}).click();
          await cut.getByLabel("X, %",{exact:true}).fill("23");
          await cut.getByRole("button",{name:"Применить параметры",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 30",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[23,10,25,25,0,1000,4]");
          await page.waitForFunction(()=>document.querySelector(".cut-graphic-overlay")?.style.left==="23%");
          await layout(page,"390 custom graphic");
          await cut.getByRole("button",{name:"Заменить текущие слои · PNG",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 31",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[10,10,25,25,0,500,3]");
          await graphic.selectOption("[10,10,20,20,0,500,1]");
          await cut.getByText("Ревизия нарезки: 32",{exact:true}).waitFor();
          const details=cut.getByText("Точная настройка слоя",{exact:true});
          if(!await cut.getByRole("button",{name:"Добавить графический слой",exact:true}).isVisible())await details.click();
          await cut.getByRole("button",{name:"Добавить графический слой",exact:true}).click();
          await cut.getByRole("button",{name:"Применить параметры",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 33",{exact:true}).waitFor();
          assert.equal(await graphic.inputValue(),"[10,10,20,20,0,500,1,20,10,20,20,0,500,2]");
          await page.waitForFunction(()=>document.querySelectorAll(".cut-graphic-overlay").length===2);
          await page.reload();
          await cut.getByText("Ревизия нарезки: 33",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelectorAll(".cut-graphic-overlay").length===2);

          await cut.getByRole("button",{name:"Добавить в монтаж · PNG",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 34",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Добавить в монтаж · MP4",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 35",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelectorAll(".cut-graphic-overlay").length===4);
          assert.equal(await cut.getByRole("button",{name:"Добавить в монтаж · PNG",exact:true}).isEnabled(),false);
          await page.reload();
          await cut.getByText("Ревизия нарезки: 35",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelectorAll(".cut-graphic-overlay").length===4);

          const motionToggle=cut.getByRole("checkbox",{name:"Движение слоя 3",exact:true});
          if(!await motionToggle.isVisible())await cut.getByText("Точная настройка слоя",{exact:true}).click();
          await motionToggle.check();
          await cut.getByLabel("Конечный X, % слоя 3",{exact:true}).fill("60");
          await cut.getByRole("button",{name:"Применить параметры",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 36",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 36",{exact:true}).waitFor();
          await cut.getByText("Точная настройка слоя",{exact:true}).click();
          assert.equal(await motionToggle.isChecked(),true);
          assert.equal(await cut.getByLabel("Конечный X, % слоя 3",{exact:true}).inputValue(),"60");
          await cut.getByLabel("Плавность слоя 3",{exact:true}).selectOption("1");
          await cut.getByRole("button",{name:"Применить параметры",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 37",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 37",{exact:true}).waitFor();
          await cut.getByText("Точная настройка слоя",{exact:true}).click();
          assert.equal(await cut.getByLabel("Плавность слоя 3",{exact:true}).inputValue(),"1");
          await cut.getByLabel("Конечный масштаб слоя 3",{exact:true}).fill("150");
          await cut.getByRole("button",{name:"Применить параметры",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 38",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 38",{exact:true}).waitFor();
          await cut.getByText("Точная настройка слоя",{exact:true}).click();
          assert.equal(await cut.getByLabel("Конечный масштаб слоя 3",{exact:true}).inputValue(),"150");
          const captionPixels=pixel=>Array.from({length:26*96},(_,i)=>pixel(15,i%96,126+Math.floor(i/96))).flat();
          let originalCaption=[];
          await checkEffectExport(38,pixel=>{
            originalCaption=captionPixels(pixel);
            const red=p=>p[0]-p[2]>100,blue=p=>p[2]-p[0]>100;
            assert.ok(red(pixel(5,20,36)),"top B-roll begins red");
            assert.ok(blue(pixel(21,20,36)),"top B-roll later blue");
            // Outside the B-roll box, verify that the moving/scaling PNG
            // occupies the right side before its exclusive 500 ms end.
            const moved=pixel(13,72,36),after=pixel(16,72,36);
            assert.ok(moved.reduce((n,v,i)=>n+Math.abs(v-after[i]),0)>80,"moving image must alter right-side pixels");
            // At frame 5 the moving PNG occludes this part of the blue solid.
            // At frame 13 the PNG has moved right; x=36 is beyond the B-roll box
            // (right edge 33.6) but within the blue solid (right edge 38.4).
            assert.ok(blue(pixel(13,36,32)),"unoccluded ordered blue solid layer");
          });
          console.log("PASS saved stacked layer export, B-roll time, moving/scaling PNG and solid stacking");
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Слои",exact:true}).click();
          const mediaFilter=cut.getByRole("group",{name:"Тип медиа"});
          await mediaFilter.getByRole("button",{name:"Звук",exact:true}).click();
          assert.equal(await cut.locator(".media-catalog article").count(),2);
          assert.equal(await cut.locator(".media-catalog img").count(),0);
          await mediaFilter.getByRole("button",{name:"Все",exact:true}).click();
          await cut.getByRole("button",{name:"Посмотреть слой 1",exact:true}).click();
          await captureV2(page,"390-editor-layers");
          console.log("PASS V2 direct track tools, quick crop and transition, media filters and layer seek");
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Текст",exact:true}).click();
          await transcript.getByRole("button",{name:"Исправить слово: Начало.",exact:true}).click();
          await transcript.getByLabel("Исправление слова",{exact:true}).fill("два слова");
          assert.equal(await transcript.getByRole("button",{name:"Сохранить слово",exact:true}).isEnabled(),false);
          await transcript.getByLabel("Исправление слова",{exact:true}).fill("Старт.");
          assert.equal(await cut.getByRole("button",{name:"Перейти к настройкам экспорта",exact:true}).isEnabled(),false);
          await captureV2(page,"390-subtitle-edit");
          await transcript.getByRole("button",{name:"Сохранить слово",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 39",{exact:true}).waitFor();
          await transcript.getByRole("button",{name:"Перейти к фразе: Старт.",exact:true}).click();
          await cut.locator(".synthetic-preview-cue").getByText("Старт.",{exact:true}).waitFor();
          await cut.getByRole("button",{name:"Отменить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 40",{exact:true}).waitFor();
          await transcript.getByRole("button",{name:"Перейти к фразе: Начало.",exact:true}).waitFor();
          await cut.getByRole("button",{name:"Повторить монтаж",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 41",{exact:true}).waitFor();
          await page.reload();
          await cut.getByText("Ревизия нарезки: 41",{exact:true}).waitFor();
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Текст",exact:true}).click();
          await transcript.getByRole("button",{name:"Перейти к фразе: Старт.",exact:true}).waitFor();
          await textToggle.click();
          await checkEffectExport(41,pixel=>{const corrected=captionPixels(pixel);assert.ok(corrected.reduce((sum,v,i)=>sum+Math.abs(v-originalCaption[i]),0)>5000,"corrected caption must change rendered pixels");});
          console.log("PASS mixed subtitle UI, undo/redo, reload and corrected MP4 pixels");
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Текст",exact:true}).click();
          const styleGroup=transcript.getByRole("group",{name:"Стиль субтитров"});
          await styleGroup.getByRole("button",{name:/Акцент/}).click();
          await cut.getByText("Ревизия нарезки: 42",{exact:true}).waitFor();
          await transcript.getByRole("button",{name:"Перейти к фразе: Старт.",exact:true}).click();
          await cut.locator('.synthetic-preview-cue[data-subtitle-style="accent"]').getByText("Старт.",{exact:true}).waitFor();
          const accentCanvas=cut.locator('.caption-canvas-overlay[data-subtitle-style="accent"] canvas');
          assert.ok(await accentCanvas.evaluate(c=>{
            const d=c.getContext("2d").getImageData(0,0,c.width,c.height).data;
            for(let i=0;i<d.length;i+=4)if(d[i]>150&&d[i+1]>120&&d[i+2]<90&&d[i+3]>64)return true;
            return false;
          }),"accent preview uses the shared caption painter");
          await captureV2(page,"390-caption-style");
          await page.reload();
          await cut.getByText("Ревизия нарезки: 42",{exact:true}).waitFor();
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Текст",exact:true}).click();
          assert.equal(await styleGroup.getByRole("button",{name:/Акцент/}).getAttribute("aria-pressed"),"true");
          await textToggle.click();
          await checkEffectExport(42,pixel=>{
            let yellow=0;for(let y=116;y<142;y++)for(let x=0;x<96;x++){const [r,g,b]=pixel(15,x,y);if(r>150&&g>120&&b<90)yellow++;}
            assert.ok(yellow>10,"accent caption must be yellow in decoded browser MP4: "+yellow);
          });
          console.log("PASS saved subtitle style, corrected text, reload and actual MP4 caption color");
          await timeline.getByRole("button",{name:"Открыть инструменты дорожки: Текст",exact:true}).click();
          await styleGroup.getByText("Свой стиль",{exact:true}).click();
          await styleGroup.getByLabel("Размер субтитров",{exact:true}).press("ArrowRight");
          await styleGroup.getByLabel("Положение субтитров",{exact:true}).press("ArrowRight");
          await styleGroup.getByLabel("Цвет субтитров",{exact:true}).fill("#ff00ff");
          await styleGroup.getByLabel("Чёрный фон",{exact:true}).uncheck();
          await styleGroup.getByRole("button",{name:"Сохранить оформление",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 43",{exact:true}).waitFor();
          await transcript.getByRole("button",{name:"Перейти к фразе: Старт.",exact:true}).click();
          await cut.locator('.synthetic-preview-cue[data-subtitle-style="custom"]').getByText("Старт.",{exact:true}).waitFor();
          const longWord="Сверхдлинноесловобезпробелов.";
          await transcript.getByRole("button",{name:"Исправить слово: Старт.",exact:true}).click();
          await transcript.getByLabel("Исправление слова",{exact:true}).fill(longWord);
          await transcript.getByRole("button",{name:"Сохранить слово",exact:true}).click();
          await cut.getByText("Ревизия нарезки: 44",{exact:true}).waitFor();
          await transcript.getByRole("button",{name:"Перейти к фразе: "+longWord,exact:true}).click();
          const customOverlay=cut.locator('.caption-canvas-overlay[data-subtitle-style="custom"]');
          await customOverlay.getByText(longWord,{exact:true}).waitFor();
          const bounds=await customOverlay.locator("canvas").evaluate(c=>{
            const d=c.getContext("2d").getImageData(0,0,c.width,c.height).data;
            let left=c.width,right=-1,count=0;
            for(let i=0;i<d.length;i+=4)if(d[i]>150&&d[i+2]>150&&d[i+1]<100&&d[i+3]>64){
              const x=i/4%c.width;left=Math.min(left,x);right=Math.max(right,x);count++;
            }
            return {left,right,count,width:c.width};
          });
          assert.ok(bounds.count>20&&bounds.left>0&&bounds.right<bounds.width-1&&bounds.right-bounds.left>bounds.width/2,"long caption is fitted within preview bounds");
          await textToggle.click();
          await checkEffectExport(44,pixel=>{
            let magenta=0;for(let y=110;y<145;y++)for(let x=0;x<96;x++){const [r,g,b]=pixel(15,x,y);if(r>150&&b>150&&g<100)magenta++;}
            assert.ok(magenta>10,"custom caption must be magenta in decoded browser MP4: "+magenta);
          });
          console.log("PASS custom subtitle controls and decoded MP4 color");

          await page.getByRole("button",{name:"Настройки",exact:true}).click();
          await page.getByText("Диагностика и тестирование",{exact:true}).click();
          await page.getByRole("button",{name:"Тестовая очередь",exact:true}).click();
          await page.getByRole("button",{name:"Новое тестовое задание",exact:true}).click();
          await page.getByLabel("Тестовый исполнитель").selectOption("mobile");
          await page.getByRole("button",{name:"Создать тестовое задание",exact:true}).click();
          await page.getByText("Телефон · В очереди",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Отменить задание",exact:true}).click();
          await page.getByText("Телефон · Отменено",{exact:true}).waitFor();
          await page.reload();
          await page.getByText("Телефон · Отменено",{exact:true}).waitFor();
          await layout(page,"390 jobs");
          console.log("PASS synthetic job creation, cancellation and reload");
          await page.getByRole("button",{name:"Новое тестовое задание",exact:true}).click();
          await page.getByLabel("Тестовый исполнитель").selectOption("mobile");
          await page.getByLabel("Тестовый результат").selectOption("failed");
          await page.getByText("Несколько тестовых заданий",{exact:true}).click();
          await page.getByLabel("Размер тестового пакета").selectOption("3");
          await page.getByRole("button",{name:"Создать тестовый пакет",exact:true}).click();
          await page.getByText("Подтверждено заданий: 1 / 3",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Повторить запрос",exact:true}).click();
          await page.getByText("Подтверждено заданий: 3 / 3",{exact:true}).waitFor();
          await page.waitForFunction(()=>document.querySelectorAll(".job-row").length===4);
          await page.reload();
          await page.waitForFunction(()=>document.querySelectorAll(".job-row").length===4);
          console.log("PASS sequential synthetic batch, lost reply, same-ID retry, reload");
          const filterJobs=page.getByRole("group",{name:"Фильтр заданий"});
          await filterJobs.getByRole("button",{name:/^Готово/}).click();
          assert.equal(await page.locator(".job-row").count(),1);
          await page.getByText("Детали задания",{exact:true}).click();
          await page.getByText("Нет готового видео для скачивания.",{exact:true}).waitFor();
          await filterJobs.getByRole("button",{name:/^В работе/}).click();
          assert.equal(await page.locator(".job-row").count(),3);
          await filterJobs.getByRole("button",{name:/^Все/}).click();
          await captureV2(page,"390-jobs");
          console.log("PASS V2 job filters, details, compact mobile queue");
          await page.getByRole("button",{name:"Настройки",exact:true}).click();
          await page.getByRole("radio",{name:/На телефоне/}).waitFor();
          assert.equal(await page.getByRole("radio",{name:/Мой компьютер/}).isChecked(),false);
          await page.getByRole("radio",{name:/На телефоне/}).check();
          await page.getByText("Подключённых исполнителей нет",{exact:true}).waitFor();
          await page.getByText("Диагностика кодеков",{exact:true}).click();
          await page.getByRole("button",{name:"Проверить локальный H.264",exact:true}).click();
          const probe=page.getByTestId("local-codec-result");
          await probe.waitFor({timeout:12000});
          const codecResult=await probe.getAttribute("data-result");
          assert.ok(["pass","unsupported","failed"].includes(codecResult));
          if(codecResult==="pass"){
            await probe.getByText(/Проверено кадров: 6/).waitFor();
            const file=probe.getByRole("link",{name:"Сохранить тестовый MP4",exact:true});
            const [download]=await Promise.all([page.waitForEvent("download"),file.click()]);
            const fs=require("node:fs"),os=require("node:os"),path=require("node:path");
            const temp=fs.mkdtempSync(path.join(os.tmpdir(),"arl-codec-"));
            try{
              const output=path.join(temp,"fixture.mp4");
              await download.saveAs(output);
              const exec=require("node:child_process").execFileSync;
              const info=JSON.parse(exec("ffprobe",["-v","error","-show_streams","-of","json",output],{encoding:"utf8"}));
              assert.equal(info.streams.length,1);
              const stream=info.streams[0];
              assert.equal(stream.codec_name,"h264");
              assert.equal(stream.width,96);
              assert.equal(stream.height,160);
              assert.equal(Number(stream.nb_frames),6);
              assert.ok(Math.abs(Number(stream.duration)-0.2)<0.001);
              const rgb=exec("ffmpeg",["-v","error","-xerror","-i",output,"-f","rawvideo","-pix_fmt","rgb24","-threads","1","-"],{maxBuffer:1024*1024});
              assert.equal(rgb.length,6*96*160*3);
              for(let i=0;i<6;i++){
                const offset=(i*96*160+80*96+48)*3;
                assert.ok(i<3?rgb[offset]-rgb[offset+2]>100:rgb[offset+2]-rgb[offset]>100);
              }
              console.log("PASS browser-generated MP4 decoded by FFmpeg: 6 frames, 0.2s");
            }finally{fs.rmSync(temp,{recursive:true,force:true});}
            await page.getByRole("button",{name:"Проверить MP4 со звуком и субтитром",exact:true}).click();
            await probe.getByText("Локальный MP4 с тестовым звуком и текстом сформирован.",{exact:true}).waitFor({timeout:12000});
            assert.equal(await probe.getAttribute("data-result"),"pass");
            const [avDownload]=await Promise.all([page.waitForEvent("download"),probe.getByRole("link",{name:"Сохранить тестовый MP4",exact:true}).click()]);
            const avTemp=fs.mkdtempSync(path.join(os.tmpdir(),"arl-av-"));
            try{
              const output=path.join(avTemp,"fixture-av.mp4");
              await avDownload.saveAs(output);
              const exec=require("node:child_process").execFileSync;
              const info=JSON.parse(exec("ffprobe",["-v","error","-show_streams","-of","json",output],{encoding:"utf8"}));
              assert.equal(info.streams.length,2);
              const video=info.streams.find(s=>s.codec_type==="video"),audio=info.streams.find(s=>s.codec_type==="audio");
              assert.equal(video.codec_name,"h264");assert.equal(Number(video.nb_frames),6);
              assert.equal(audio.codec_name,"aac");assert.equal(Number(audio.sample_rate),48000);
              assert.equal(audio.channels,1);assert.equal(Number(audio.nb_frames),9);
              assert.ok(Math.abs(Number(audio.duration)-0.192)<0.001);
              const pcm=exec("ffmpeg",["-v","error","-xerror","-i",output,"-map","0:a:0","-f","s16le","-"],{maxBuffer:1024*1024});
              assert.equal(pcm.length,9216*2);
              let energy=0, crossings=0,prev=0;
              for(let i=2048;i<pcm.length;i+=2){
                const v=pcm.readInt16LE(i);
                energy+=v*v;
                if(i>2048&&((v<0&&prev>=0)||(v>=0&&prev<0)))crossings++;
                prev=v;
              }
              assert.ok(Math.sqrt(energy/(8192))>100,"audible tone");
              assert.ok(crossings>110&&crossings<190,"approximately 440 Hz");
              const rgb=exec("ffmpeg",["-v","error","-xerror","-i",output,"-map","0:v:0","-f","rawvideo","-pix_fmt","rgb24","-threads","1","-"],{maxBuffer:1024*1024});
              assert.equal(rgb.length,6*96*160*3);
              for(let i=0;i<6;i++){
                const px=(x,y)=>(i*96*160+y*96+x)*3;
                const edge=px(4,130),center=px(48,80);
                assert.ok(rgb[edge]<25&&rgb[edge+1]<25&&rgb[edge+2]<25,"subtitle background");
                assert.ok(i<3?rgb[center]-rgb[center+2]>100:rgb[center+2]-rgb[center]>100);
                let white=0;
                for(let y=132;y<146;y++)for(let x=20;x<76;x++){
                  const p=px(x,y);if(rgb[p]>180&&rgb[p+1]>180&&rgb[p+2]>180)white++;
                }
                assert.ok(white>10,"burned subtitle glyphs");
              }
              console.log("PASS browser-generated H.264/AAC MP4 with burned text");
            }finally{fs.rmSync(avTemp,{recursive:true,force:true});}
          }
          if(codecResult==="pass"){
            await page.getByRole("button",{name:"Проверить локальную нарезку",exact:true}).click();
            await probe.getByText("Локальная тестовая нарезка сформирована.",{exact:true}).waitFor({timeout:12000});
            await probe.getByText("Декодировано исходных кадров: 18",{exact:true}).waitFor();
            const [cutDownload]=await Promise.all([page.waitForEvent("download"),probe.getByRole("link",{name:"Сохранить тестовый MP4",exact:true}).click()]);
            const fs=require("node:fs"),os=require("node:os"),path=require("node:path"),exec=require("node:child_process").execFileSync;
            const temp=fs.mkdtempSync(path.join(os.tmpdir(),"arl-local-cut-"));
            try{
              const output=path.join(temp,"cut.mp4");await cutDownload.saveAs(output);
              const info=JSON.parse(exec("ffprobe",["-v","error","-show_streams","-of","json",output],{encoding:"utf8"}));
              assert.equal(info.streams.length,1);assert.equal(Number(info.streams[0].nb_frames),12);
              assert.ok(Math.abs(Number(info.streams[0].duration)-0.4)<0.001);
              const rgb=exec("ffmpeg",["-v","error","-xerror","-i",output,"-f","rawvideo","-pix_fmt","rgb24","-threads","1","-"],{maxBuffer:1024*1024});
              assert.equal(rgb.length,12*96*160*3);
              for(let i=0;i<12;i++){
                const p=(i*96*160+80*96+48)*3;
                assert.ok(i<6?rgb[p+2]-rgb[p]>100:rgb[p]-rgb[p+2]>100,"reordered frame");
              }
              console.log("PASS decoded 18-frame source to local twelve-frame reordered cut, middle source fragment omitted");
            }finally{fs.rmSync(temp,{recursive:true,force:true});}
          }
          await page.getByRole("button",{name:"Проверить кодирование AAC",exact:true}).click();
          const native=page.getByTestId("native-aac-result");await native.waitFor({timeout:12000});
          const nativeResult=await native.getAttribute("data-result");
          assert.ok(["pass","unsupported"].includes(nativeResult),"native AAC failed: "+await native.innerText());
          console.log("Native AAC encode/decode result: "+nativeResult);
          console.log("Local codec probe result (not mobile readiness): "+codecResult);
          assert.equal(await page.getByRole("button",{name:"Запустить рендер",exact:true}).isDisabled(),true);
          await page.getByText("Расширенные параметры монтажа и рендера",{exact:true}).click();
          await page.getByLabel("Число роликов для пробной настройки").fill("7");
          await page.getByLabel("Профиль для пробной настройки").selectOption("hevc");
          const previewRequest=page.waitForRequest(req=>req.url().includes("/api/pipeline-settings?"));
          await page.getByRole("button",{name:"Проверить настройки",exact:true}).click();
          const previewUrl=new URL((await previewRequest).url());
          assert.equal(previewUrl.searchParams.get("clips"),"7");
          assert.equal(previewUrl.searchParams.get("profile"),"hevc");
          await page.getByText("Пробные параметры допустимы. Ничего не сохранено.",{exact:true}).waitFor();
          await page.getByText("Модули и пресеты",{exact:true}).click();
          await page.getByLabel("Подбор хуков (резервный поиск)",{exact:true}).selectOption("on");
          await page.getByLabel("Фоновая музыка",{exact:true}).selectOption("on");
          await page.getByRole("button",{name:"Показать изменения",exact:true}).click();
          await page.getByText("Потребуется пересчитать: новые предложения, рендер",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Сбросить пробные изменения",exact:true}).click();
          await page.getByLabel("Фоновая музыка",{exact:true}).waitFor();
          assert.equal(await page.getByLabel("Фоновая музыка",{exact:true}).inputValue(),"");
          await page.getByLabel("Подбор хуков (резервный поиск)",{exact:true}).selectOption("on");
          await page.getByLabel("Нормализация громкости",{exact:true}).selectOption("off");
          await page.getByLabel("Название пресета",{exact:true}).fill("Тестовый пресет");
          await page.getByRole("button",{name:"Сохранить пресет",exact:true}).click();
          assert.equal(await page.getByLabel("Мои пресеты",{exact:true}).inputValue(),"Тестовый пресет");
          await page.reload();
          await page.getByText("Модули и пресеты",{exact:true}).click();
          await page.getByLabel("Мои пресеты",{exact:true}).selectOption("Тестовый пресет");
          await page.getByRole("button",{name:"Загрузить пресет в черновик",exact:true}).click();
          assert.equal(await page.getByLabel("Подбор хуков (резервный поиск)",{exact:true}).inputValue(),"on");
          assert.equal(await page.getByLabel("Нормализация громкости",{exact:true}).inputValue(),"off");
          assert.equal(await page.getByLabel("Фоновая музыка",{exact:true}).inputValue(),"");
          await page.getByRole("button",{name:"Показать изменения",exact:true}).click();
          await page.getByText("Потребуется пересчитать: новые предложения, рендер",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Удалить пресет",exact:true}).click();
          assert.equal(await page.getByLabel("Мои пресеты",{exact:true}).locator("option").count(),1);
          await page.getByRole("button",{name:"Сбросить пробные изменения",exact:true}).click();
          console.log("PASS local module presets save, reload, explicit off, preview and delete");
          console.log("PASS independent module draft preview and reset");
          await page.getByText("Локальные медиа",{exact:true}).click();
          const shelf=page.getByRole("region",{name:"Локальная библиотека медиа"});
          const picker=shelf.getByLabel("Выбрать локальные файлы",{exact:true});
          const png={name:"local-fixture.png",mimeType:"image/png",buffer:Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0uUAAAAASUVORK5CYII=","base64")};
          const requests=[];
          const observe=req=>{if(!["GET","HEAD"].includes(req.method()))requests.push(req.url());};
          page.on("request",observe);
          try{
            await picker.setInputFiles(png);
            await shelf.getByText("local-fixture.png",{exact:true}).waitFor();
            await shelf.getByText("Выбрано файлов: 1",{exact:true}).waitFor();
            await picker.setInputFiles({...png,name:"copy.png"});
            await shelf.getByText("Добавлено: 0 · Дубликатов: 1 · Отклонено: 0",{exact:true}).waitFor();
            await picker.setInputFiles({name:"broken.png",mimeType:"image/png",buffer:Buffer.from("not PNG")});
            await shelf.getByText("Добавлено: 0 · Дубликатов: 0 · Отклонено: 1",{exact:true}).waitFor();
            await shelf.getByRole("button",{name:"Убрать local-fixture.png",exact:true}).click();
            await shelf.getByText("Выбрано файлов: 0",{exact:true}).waitFor();
            await picker.setInputFiles(png);
            await shelf.getByText("Выбрано файлов: 1",{exact:true}).waitFor();
            await page.reload();
            await page.getByText("Локальные медиа",{exact:true}).click();
            await shelf.getByText("Выбрано файлов: 0",{exact:true}).waitFor();
            assert.deepEqual(requests,[],"local file selection must not write over HTTP");
          }finally{page.off("request",observe);}
          console.log("PASS local media selection, digest dedup, reject invalid header, remove, no upload, reload clears");
          await captureV2(page,"390-settings");
          await layout(page,"390 render modes/settings");
          console.log("PASS read-only configured settings and typed override preview");
          await page.getByRole("button",{name:"Мои видео",exact:true}).click();
          await page.locator(".source-row").first().waitFor();
          console.log("PASS explicit render mode, no fake ready target or launch");
        }
        if(width<=700){const filters=page.getByRole("button",{name:/^Фильтры/});if(await filters.getAttribute("aria-expanded")==="false")await filters.click();}
        await page.getByRole("button", {name: "L", exact: true}).click();
        await layout(page, width + " projects");
        if(width===1440){
          await page.getByRole("button",{name:"Открыть деморедактор",exact:true}).click();
          await page.getByRole("region",{name:"Многодорожечный таймлайн"}).waitFor();
          await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.readyState>=1);
          await layout(page,"1440 editor");
          await captureV2(page,"1440-editor-workbench");
          await page.getByRole("button",{name:"Мои видео",exact:true}).click();
          await page.locator(".source-row").first().waitFor();
        }
        assert.equal(await page.locator(".source-row").getByText("Не обработан", {exact: true}).count(), 1);
        assert.equal(await page.getByRole("button", {name: "Новый исходник", exact: true}).last().isDisabled(), true);
        const project = page.locator(".source-name button").first();
        if (width < 701) await project.tap(); else await project.click();
        await page.getByRole("button", {name: "Смотреть по порядку"}).waitFor();
        await layout(page, width + " grid");
        if(width===390){
          const batch=page.getByRole("region",{name:"Пакетный экспорт",exact:true});
          const writes=[];const observe=req=>{if(!["GET","HEAD"].includes(req.method()))writes.push(req.url());};
          page.on("request",observe);
          try{
            await batch.getByRole("button",{name:"Пакетный экспорт",exact:true}).click();
            await batch.getByRole("checkbox",{name:/r01/}).check();
            assert.equal(await batch.getByRole("button",{name:"Проверить планы клипов"}).isDisabled(),true);
            await batch.getByRole("checkbox",{name:/r02/}).check();
            await batch.getByLabel("Место исполнения").selectOption("desktop");
            await batch.getByText("Нет подтверждённых исполнителей этого типа.",{exact:true}).waitFor();
            await batch.getByRole("button",{name:"Проверить планы клипов"}).click();
            await batch.getByText(/Проверены планы: 2/).waitFor();
            assert.equal(await batch.getByRole("button",{name:"Запустить пакетный экспорт"}).isDisabled(),true);
            await layout(page,"390 batch draft");
            await batch.getByRole("checkbox",{name:/r02/}).uncheck();
            assert.equal(await batch.getByText(/Проверены планы: 2/).count(),0);
            await batch.getByRole("button",{name:"Закрыть выбор клипов"}).click();
            assert.deepEqual(writes,[]);
            console.log("PASS selected clip batch plan binding and no execution");
          }finally{page.off("request",observe);}
        }
        if(width===390||width===1440)await captureV2(page,width+"-clip-grid");
        await page.getByRole("button", {name: "Список", exact: true}).click();
        await page.getByRole("button", {name: "Открыть r01", exact: true}).focus();
        await layout(page, width + " table");
        await page.keyboard.press("Enter");
        await page.locator(".review-video").waitFor();
        await layout(page, width + " player");
        if (width === 390) {
          await page.getByRole("button",{name:"Открыть текст плана",exact:true}).click();
          await page.getByText("Хук",{exact:true}).waitFor();
          assert.equal(await page.locator(".plan-word").count(),2);
          await layout(page,"390 text plan");
          await page.getByRole("button",{name:"Скрыть текст плана",exact:true}).click();
          console.log("PASS revision-bound text plan, repeated hook occurrence and mobile layout");
          await page.getByRole("button",{name:"Следующий →",exact:true}).click();
          await page.waitForURL(/\/r02/);
          await page.locator('video.review-video[src^="/api/media/DEMO/r02?"]').waitFor();
          await page.getByRole("button",{name:"← Предыдущий",exact:true}).click();
          await page.waitForURL(/\/r01/);
          await page.locator('video.review-video[src^="/api/media/DEMO/r01?"]').waitFor();
          await page.locator('video.review-video[src^="/api/media/DEMO/r02?"]').waitFor({state:"detached"});
          console.log("PASS V2 previous/next clip and exact media identity");
          await page.getByRole("button",{name:"Добавить комментарий",exact:true}).click();
          await page.getByLabel("Комментарий (необязательно)").fill("Синтетическая оценка");
          await page.getByRole("button", {name: "Оставить", exact: true}).click();
          await page.getByText("Сохранено: Оставить", {exact:true}).waitFor();
          await page.reload();
          await page.getByText("Сохранено: Оставить", {exact:true}).waitFor();
          assert.equal(await page.getByLabel("Комментарий (необязательно)").inputValue(), "Синтетическая оценка");
          await captureV2(page,"390-review-compact");
          console.log("PASS review save and reload (mock API, synthetic video)");
          await page.getByRole("button",{name:"Сравнить варианты",exact:true}).click();
          await page.getByRole("button",{name:"Выбрать Б",exact:true}).waitFor();
          await layout(page, "390 comparison");
          await page.getByLabel("Звук",{exact:true}).selectOption("b");
          assert.deepEqual(await page.locator(".comparison-video").evaluateAll(vs=>vs.map(v=>v.muted)), [true,false]);
          await page.getByLabel("Общая позиция").focus();
          await page.keyboard.press("Home");
          await page.keyboard.press("ArrowRight");
          await page.waitForFunction(()=> {
            const vs=[...document.querySelectorAll(".comparison-video")];
            return vs.length===2 && vs.every(v=>Math.abs(v.currentTime-0.05)<0.04);
          });
          console.log("PASS common seek and single audio selection");
          await page.getByLabel("Комментарий к выбору").fill("Сравнение");
          await page.getByRole("button",{name:"Выбрать Б",exact:true}).click();
          await page.getByText("Выбран: variant_b",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Закрыть сравнение",exact:true}).click();
          await page.getByRole("button",{name:"Сравнить варианты",exact:true}).click();
          await page.getByText("Выбран: variant_b",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Закрыть сравнение",exact:true}).click();
          console.log("PASS comparison choice and reopen (mock API)");
        }
        await page.getByRole("button", {name: "variant_b", exact: true}).click();
        await page.waitForURL(/v=_gate%2Fvariant_b/);
        await page.locator(".review-video").waitFor();
        assert.match(await page.locator(".review-video").getAttribute("src"), /variant=_gate%2Fvariant_b/);
        if (width === 390) await page.getByText("Не оценён", {exact:true}).waitFor();
        await page.reload();
        await page.locator(".review-video").waitFor();
        assert.match(await page.locator(".review-video").getAttribute("src"), /variant=_gate%2Fvariant_b/);
        await page.goBack();
        await page.getByRole("button", {name: "Смотреть по порядку"}).waitFor();
        await page.getByRole("button", {name: "Мои видео", exact: true}).click();
        await page.locator(".source-row").first().waitFor();
        assert.deepEqual(errors, []);
        console.log("PASS responsive project/overview/review/navigation " + width + "px");
      } finally { await ctx.close(); }
    }
    for (const mode of ["empty", "error"]) {
      const page = await browser.newPage({viewport: {width: 390, height: 850}});
      try {
        await mock(page, mode);
        await page.goto(base + "/#/");
        await page.getByText(mode === "empty" ? "Пока нет видео" : /Ошибка:/).waitFor({timeout: 20000});
        await layout(page, mode);
        console.log("PASS " + mode);
      } finally { await page.close(); }
    }
  } finally { await browser.close(); }
}
main().catch(e => { console.error(e); process.exitCode = 1; });
