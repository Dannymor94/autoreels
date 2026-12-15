// C2: generated full-pipeline source, actual HTTPS click, selection, edit, export.
const assert=require("node:assert/strict");
const {performance}=require("node:perf_hooks");
const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const base="https://127.0.0.1:8768";
async function waitExport(request, admitted, timeoutMs=90000){
  const deadline=performance.now()+timeoutMs;
  const terminal=new Set(["success","empty","failed","cancelled","reconcile","preparation_unconfirmed"]);
  let last=admitted;
  while(performance.now()<deadline){
    const response=await request.get(base+"/api/registered-export",{
      timeout:Math.max(1,Math.ceil(deadline-performance.now()))
    });
    try{
      const raw=await response.text();
      assert.equal(response.status(),200,"Export status: "+raw);
      last=JSON.parse(raw);
      assert.equal(last.op_id,admitted.op_id,"Export operation changed: "+raw);
      assert.equal(last.editor_revision,admitted.editor_revision);
      assert.equal(last.plan_sha256,admitted.plan_sha256);
      assert.equal(last.clip_uid,admitted.clip_uid);
      if(terminal.has(last.status))return last;
      assert.ok(["queued","running","cancelling"].includes(last.status),"Unexpected export state: "+raw);
    }finally{await response.dispose();}
    const remaining=deadline-performance.now();
    if(remaining>0)await new Promise(resolve=>setTimeout(resolve,Math.min(500,remaining)));
  }
  throw Error("Export did not reach a terminal state: "+JSON.stringify(last));
}
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    const ctx=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844}});
    assert.equal((await ctx.request.get(base+"/api/local-analysis")).status(),401);
    await ctx.setExtraHTTPHeaders({Authorization:"Basic "+Buffer.from("owner:synthetic-only-not-a-real-password").toString("base64")});
    const page=await ctx.newPage();
    await page.goto(base+"/#/");
    const get=p=>page.evaluate(async p=>{const r=await fetch(p);if(!r.ok)throw Error(p+" "+r.status);return r.json()},p);
    const put=(p,b)=>page.evaluate(async({p,b})=>{const r=await fetch(p,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});return {status:r.status,data:r.ok?await r.json():null}}, {p,b});
    const card=page.getByRole("region",{name:"Добавленное видео"});
    const start=card.getByRole("button",{name:"Сделать короткие ролики",exact:true});
    await start.waitFor();
    const source=await get("/api/local-intake"),ready=await get("/api/local-analysis");
    assert.equal(ready.full_pipeline,true);assert.equal(ready.status,"ready");
    assert.equal(ready.source_id,source.source_id);
    assert.equal((await get("/api/registered-editor")).enabled,false);
    await start.click();
    await card.getByRole("heading",{name:"Предложенные ролики"}).waitFor({timeout:90000});
    const done=await get("/api/local-analysis");
    assert.equal(done.status,"success");assert.equal(done.accepted_label,null);
    assert.match(done.artifact_sha256,/^[a-f0-9]{64}$/);assert.ok(done.labels.length);
    assert.equal(done.source_sha256,source.source_sha256);
    const body={label:done.labels[0],proposal_sha256:done.artifact_sha256};
    assert.equal((await put("/api/autocut-proposal",{...body,proposal_sha256:"0".repeat(64)})).status,409);
    assert.equal((await ctx.request.put(base+"/api/autocut-proposal",{data:body})).status(),403);
    assert.equal((await get("/api/registered-editor")).enabled,false);
    await card.getByRole("button",{name:"Редактировать ролик: "+done.titles[0],exact:true}).first().click();
    const editor=page.getByRole("region",{name:"Зарегистрированный редактор"});
    await editor.getByText(/^Ревизия: 0 ·/).waitFor({timeout:90000});
    const initial=await get("/api/registered-editor");
    assert.equal(initial.plan.recorded_source_id,"full:"+source.source_sha256);
    assert.equal((await get("/api/local-analysis")).accepted_label,body.label);
    const wordButton=editor.locator(".plan-window .synthetic-word-list button").first();
    const word=await wordButton.innerText();
    await wordButton.click();
    await editor.getByLabel("Исправить написание").fill(word+"!");
    await editor.getByRole("button",{name:"Сохранить слово",exact:true}).click();
    await editor.getByText(/^Ревизия: 1 ·/).waitFor();
    const edited=await get("/api/registered-editor");
    assert.notEqual(edited.plan_sha256,initial.plan_sha256);
    assert.equal((await put("/api/autocut-proposal",body)).data.plan_sha256,edited.plan_sha256);
    const sourceUrl="/api/registered-editor/source?"+new URLSearchParams({revision:edited.revision,plan_sha256:edited.plan_sha256,clip_uid:edited.clip_uid});
    assert.equal((await ctx.request.get(base+sourceUrl,{headers:{Range:"bytes=0-31"}})).status(),206);
    await page.reload();
    await editor.getByText(/^Ревизия: 1 ·/).waitFor();
    const exp=editor.getByRole("region",{name:"Тестовый экспорт"});
    // The click does not await asynchronous admission. Observe the actual
    // request/response before polling; never mistake an in-flight PUT or
    // transient GET error for a terminal execution state.
    const [admission]=await Promise.all([
      page.waitForResponse(r=>new URL(r.url()).pathname==="/api/registered-export"
        &&r.request().method()==="PUT",{timeout:30000}),
      exp.getByRole("button",{name:"Запустить рендер ревизии 1",exact:true}).click()
    ]);
    const admissionRaw=await admission.text();
    assert.equal(admission.status(),200,"Export admission: "+admissionRaw);
    const admitted=JSON.parse(admissionRaw);
    assert.equal(admitted.status,"queued",admissionRaw);
    assert.equal(admitted.editor_revision,edited.revision);
    assert.equal(admitted.plan_sha256,edited.plan_sha256);
    assert.equal(admitted.clip_uid,edited.clip_uid);
    assert.ok(admitted.op_id);
    console.log("UX-C2 export admission PASS:",admitted.op_id);
    const output=await waitExport(ctx.request,admitted);
    assert.equal(output.status,"success",JSON.stringify(output));
    assert.equal(output.plan_sha256,edited.plan_sha256);
    assert.equal(output.editor_revision,edited.revision);
    assert.equal(output.clip_uid,edited.clip_uid);
    await exp.getByRole("link",{name:"Скачать MP4"}).waitFor();
    assert.equal(output.artifact_ready,true);
    const range=await ctx.request.get(base+"/api/registered-export/artifact?artifact="+output.artifact_sha256,{headers:{Range:"bytes=0-31"}});
    assert.equal(range.status(),206);assert.equal((await range.body()).length,32);
    await page.goto(base+"/#/");
    await card.getByRole("button",{name:"Открыть редактор",exact:true}).waitFor();
    await card.getByRole("button",{name:"Открыть редактор",exact:true}).click();
    await editor.getByText(/^Ревизия: 1 ·/).waitFor();
    assert.equal((await get("/api/registered-editor")).plan_sha256,edited.plan_sha256);
    console.log("UX-C2 PASS: full generated analysis via HTTPS UI -> explicit proposal -> same-source saved edit -> validated MP4 -> reopen");
  }finally{await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
