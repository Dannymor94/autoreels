// B2B: actual HTTPS UI click -> durable queue -> existing supervised Autocut.
const assert=require("node:assert/strict");
const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const base="https://127.0.0.1:8768";
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    const context=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844}});
    assert.equal((await context.request.get(base+"/api/local-analysis")).status(),401);
    await context.setExtraHTTPHeaders({Authorization:"Basic "+Buffer.from("owner:synthetic-only-not-a-real-password").toString("base64")});
    const page=await context.newPage();
    await page.goto(base+"/#/sources");
    const card=page.getByRole("region",{name:"Добавленное видео"});
    const get=path=>page.evaluate(async p=>{const r=await fetch(p);if(!r.ok)throw Error(String(r.status));return r.json();},path);
    const start=card.getByRole("button",{name:"Сделать короткие ролики",exact:true});
    await start.waitFor();
    const source=await get("/api/local-intake"),before=await get("/api/local-analysis");
    assert.equal(before.status,"ready");assert.deepEqual(before.titles,[]);
    assert.equal(before.source_id,source.source_id);assert.equal(before.source_sha256,source.source_sha256);
    const invalid=await page.evaluate(async s=>{
      const r=await fetch("/api/local-analysis",{method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({source_id:s.source_id,source_sha256:"0".repeat(64)})});
      return r.status;
    },source);
    assert.equal(invalid,409);assert.equal((await get("/api/local-analysis")).status,"ready");
    const denied=await context.request.put(base+"/api/local-analysis",{data:{source_id:source.source_id,source_sha256:source.source_sha256}});
    assert.equal(denied.status(),403);assert.equal((await get("/api/local-analysis")).status,"ready");
    await start.click();
    await card.getByRole("heading",{name:"Предложенные ролики"}).waitFor({timeout:90000});
    const done=await get("/api/local-analysis");
    assert.equal(done.status,"success");assert.equal(done.source_sha256,source.source_sha256);
    assert.equal(done.source_id,source.source_id);assert.ok(done.titles.length);
    assert.equal(await start.count(),0);
    await page.reload();
    await card.getByRole("heading",{name:"Предложенные ролики"}).waitFor();
    assert.deepEqual(await get("/api/local-analysis"),done);
    const replay=await page.evaluate(async s=>{
      const r=await fetch("/api/local-analysis",{method:"PUT",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({source_id:s.source_id,source_sha256:s.source_sha256})});
      if(!r.ok)throw Error(String(r.status));return r.json();
    },source);
    assert.deepEqual(replay,done);
    assert.equal((await get("/api/registered-editor")).enabled,false);
    console.log("UX-B2B PASS: source-bound UI start, actual queued offline analysis, proposals, persisted state and exact replay; no auto approval");
  }finally{await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
