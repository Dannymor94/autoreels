// Explicit generated Autocut plan through the actual existing private editor.
const assert=require("node:assert/strict");
const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const base="https://127.0.0.1:8768";
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    const context=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844},
      httpCredentials:{username:"owner",password:"synthetic-only-not-a-real-password"}});
    try{
      const page=await context.newPage();
      await page.goto(base+"/#/editor");
      const editor=page.getByRole("region",{name:"Зарегистрированный редактор"});
      await editor.getByText("Autocut · утверждённый синтетический клип",{exact:true}).waitFor();
      const get=path=>page.evaluate(async p=>{const r=await fetch(p);if(!r.ok)throw Error(String(r.status));return r.json();},path);
      const initial=await get("/api/registered-editor");
      assert.match(initial.project_id,/^autocut-[a-f0-9]{56}$/);
      assert.equal(initial.revision,0);
      assert.equal(initial.clips.length,1);
      assert.ok(initial.plan.planned_duration_s>10&&initial.plan.planned_duration_s<=60);
      const first=editor.locator(".plan-window .synthetic-word-list button").first();
      const word=await first.innerText();
      await first.click();
      await editor.getByLabel("Исправить написание").fill(word+"!");
      await editor.getByRole("button",{name:"Сохранить слово",exact:true}).click();
      await editor.getByText(/^Ревизия: 1 ·/).waitFor();
      const edited=await get("/api/registered-editor");
      assert.equal(edited.project_id,initial.project_id);
      assert.equal(edited.revision,1);
      assert.notEqual(edited.plan_sha256,initial.plan_sha256);
      assert.deepEqual(edited.clips,initial.clips);
      await page.reload();
      await editor.getByText(/^Ревизия: 1 ·/).waitFor();
      const exp=editor.getByRole("region",{name:"Тестовый экспорт"});
      await exp.getByRole("button",{name:"Запустить рендер ревизии 1",exact:true}).click();
      await page.waitForFunction(async ()=>{
        const r=await fetch("/api/registered-export");
        if(!r.ok)throw Error("export GET "+r.status);
        const s=await r.json();
        if(["failed","cancelled","reconcile","empty","preparation_unconfirmed"].includes(s.status))
          throw Error("export terminal failure: "+JSON.stringify(s));
        return s.status==="success";
      },{},{timeout:90000});
      await exp.getByRole("link",{name:"Скачать MP4",exact:true}).waitFor();
      const artifact=await get("/api/registered-export");
      assert.equal(artifact.status,"success");
      assert.equal(artifact.editor_revision,1);
      assert.equal(artifact.plan_sha256,edited.plan_sha256);
      assert.equal(artifact.clip_uid,edited.clip_uid);
      assert.match(artifact.artifact_sha256,/^[a-f0-9]{64}$/);
      await page.waitForFunction(()=>{const v=document.querySelector("video[aria-label='Готовый тестовый MP4']");return v&&v.readyState>=1&&v.videoWidth===360&&v.videoHeight===640&&v.duration>10;},{},{timeout:20000});
      const stale=await page.evaluate(async hash=>{const r=await fetch("/api/registered-export/artifact?artifact="+hash,{headers:{Range:"bytes=0-31"}});return r.status;},"0".repeat(64));
      assert.equal(stale,409);
      console.log("WORK-03 PASS: actual Autocut plan edited in HTTPS UI, saved revision rendered as decoded MP4");
    }finally{await context.close();}
  }finally{await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
