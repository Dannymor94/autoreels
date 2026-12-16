// D3C-D: real HTTPS UI for two explicitly prepared synthetic sources.
// Actual analysis child, FFmpeg, edit, frozen export; inference doubles only.
const assert=require("node:assert/strict");
const fs=require("node:fs");
const crypto=require("node:crypto");
const {performance}=require("node:perf_hooks");
const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const base="https://127.0.0.1:8768", proof=process.env.ARL_PRIVATE_TEST_ROOT+"-proof.json";
const scope=item=>new URLSearchParams({source_id:item.source_id,source_sha256:item.source_sha256});
const url=(p,item)=>p+(p.includes("?")?"&":"?")+scope(item);
const route=item=>base+"/#/editor/"+item.source_id+"/"+item.source_sha256;
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    const ctx=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844}});
    await ctx.setExtraHTTPHeaders({Authorization:"Basic "+Buffer.from("owner:synthetic-only-not-a-real-password").toString("base64")});
    const page=await ctx.newPage();
    const get=async p=>{const r=await ctx.request.get(base+p);try{const raw=await r.text();assert.equal(r.status(),200,raw);return JSON.parse(raw);}finally{await r.dispose();}};
    const items=await get("/api/local-library");
    assert.equal(items.length,2);
    assert.notEqual(items[0].source_id,items[1].source_id);
    assert.notEqual(items[0].source_sha256,items[1].source_sha256);
    const editor=page.getByRole("region",{name:"Зарегистрированный редактор"});
    const library=page.getByRole("region",{name:"Локальная библиотека"});
    const reopen=process.argv.includes("--reopen");
    const saved=reopen?JSON.parse(fs.readFileSync(proof,"utf8")):[];
    async function check(item,expected){
      const actual=await get(url("/api/registered-editor",item));
      assert.equal(actual.plan.recorded_source_id,"full:"+item.source_sha256);
      assert.equal(actual.revision,1);
      assert.equal(actual.plan_sha256,expected.plan_sha256);
      assert.equal(actual.clip_uid,expected.clip_uid);
      const output=await get(url("/api/registered-export",item));
      assert.equal(output.status,"success",JSON.stringify(output));
      assert.equal(output.artifact_ready,true);
      assert.equal(output.op_id,expected.op_id);
      assert.equal(output.artifact_sha256,expected.artifact_sha256);
      assert.equal(output.plan_sha256,expected.plan_sha256);
      await editor.getByRole("link",{name:"Скачать MP4"}).waitFor();
      const href=await editor.getByRole("link",{name:"Скачать MP4"}).getAttribute("href");
      const q=new URL(href,base).searchParams;
      assert.equal(q.get("source_id"),item.source_id);
      assert.equal(q.get("source_sha256"),item.source_sha256);
      assert.equal(q.get("artifact"),expected.artifact_sha256);
      const r=await ctx.request.get(base+href);
      try{assert.equal(r.status(),200);assert.equal(crypto.createHash("sha256").update(await r.body()).digest("hex"),expected.artifact_sha256);}
      finally{await r.dispose();}
    }
    for(let i=0;i<items.length;i++){
      const item=items[i];
      if(reopen){
        await page.goto(route(item));
        await editor.getByText(/^Ревизия: 1 ·/).waitFor();
        await check(item,saved.find(x=>x.source_id===item.source_id));
        continue;
      }
      await page.goto(base+"/#/");
      await library.getByRole("heading",{name:"Добавленные видео · 2"}).waitFor();
      const card=library.locator(".project-list > li").nth(i);
      await card.getByRole("button",{name:"Открыть видео",exact:true}).click();
      const start=card.getByRole("button",{name:"Сделать короткие ролики",exact:true});
      await start.click();
      await card.getByRole("heading",{name:"Предложенные ролики"}).waitFor({timeout:120000});
      const done=await get(url("/api/local-analysis",item));
      assert.equal(done.status,"success");assert.equal(done.accepted_label,null);
      assert.equal(done.source_id,item.source_id);
      assert.equal(done.source_sha256,item.source_sha256);
      assert.ok(done.labels.length>0);
      if(i===0)assert.equal((await get(url("/api/local-analysis",items[1]))).status,"ready");
      await card.getByRole("button",{name:"Редактировать ролик: "+done.titles[0],exact:true}).first().click();
      await editor.getByText(/^Ревизия: 0 ·/).waitFor({timeout:90000});
      assert.equal(page.url(),route(item));
      const initial=await get(url("/api/registered-editor",item));
      assert.equal(initial.plan.recorded_source_id,"full:"+item.source_sha256);
      const wordButton=editor.locator(".plan-window .synthetic-word-list button").first();
      const word=await wordButton.innerText();
      await wordButton.click();
      await editor.getByLabel("Исправить написание").fill(word+(i===0?"!":"?"));
      if(i===0){
        // Direct hash transition between different scopes must not discard a draft.
        await page.evaluate(hash=>location.hash=hash,"#/editor/"+items[1].source_id+"/"+items[1].source_sha256);
        await editor.getByRole("region",{name:"Несохранённая правка"}).waitFor();
        assert.equal(page.url(),route(item));
        await editor.getByRole("button",{name:"Остаться",exact:true}).click();
        assert.equal(await editor.getByLabel("Исправить написание").inputValue(),word+"!");
      }
      await editor.getByRole("button",{name:"Сохранить слово",exact:true}).click();
      await editor.getByText(/^Ревизия: 1 ·/).waitFor();
      const edited=await get(url("/api/registered-editor",item));
      assert.notEqual(edited.plan_sha256,initial.plan_sha256);
      const preview=await editor.getByLabel("Исходник по плану").getAttribute("src");
      assert.equal(new URL(preview,base).searchParams.get("source_id"),item.source_id);
      const range=await ctx.request.get(base+preview,{headers:{Range:"bytes=0-31"}});
      assert.equal(range.status(),206);await range.dispose();
      const exp=editor.getByRole("region",{name:"Тестовый экспорт"});
      const [admission]=await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname==="/api/registered-export"
          &&new URL(r.url()).searchParams.get("source_id")===item.source_id&&r.request().method()==="PUT"),
        exp.getByRole("button",{name:"Запустить рендер ревизии 1",exact:true}).click()
      ]);
      const admitted=await admission.json();
      assert.equal(admission.status(),200,JSON.stringify(admitted));
      assert.equal(admitted.status,"queued");assert.equal(admitted.plan_sha256,edited.plan_sha256);
      const deadline=performance.now()+90000;
      let output;
      do{
        output=await get(url("/api/registered-export",item));
        assert.equal(output.op_id,admitted.op_id);
        assert.equal(output.plan_sha256,edited.plan_sha256);
        if(output.status==="success")break;
        assert.ok(["queued","running"].includes(output.status),JSON.stringify(output));
        await new Promise(resolve=>setTimeout(resolve,300));
      }while(performance.now()<deadline);
      assert.equal(output.status,"success",JSON.stringify(output));
      const expected={source_id:item.source_id,plan_sha256:edited.plan_sha256,clip_uid:edited.clip_uid,
        op_id:output.op_id,artifact_sha256:output.artifact_sha256};
      await check(item,expected);saved.push(expected);
    }
    assert.notEqual(saved[0].plan_sha256,saved[1].plan_sha256);
    assert.notEqual(saved[0].op_id,saved[1].op_id);
    assert.notEqual(saved[0].artifact_sha256,saved[1].artifact_sha256);
    // Reopen first after second completes; verify preserved exact edit/output.
    await page.goto(route(items[0]));
    await editor.getByText(/^Ревизия: 1 ·/).waitFor();
    await check(items[0],saved.find(x=>x.source_id===items[0].source_id));
    const other=items[1],first=saved.find(x=>x.source_id===items[0].source_id);
    assert.equal((await ctx.request.get(base+url("/api/registered-export/artifact?artifact="+first.artifact_sha256,other))).status(),409);
    if(!reopen)fs.writeFileSync(proof,JSON.stringify(saved),{mode:0o600});
    console.log(reopen?"UX-D3C-RESTART PASS: actual server restart, both saved revisions and full MP4 hashes":"UX-D3C-D PASS: two source-scoped browser analysis/edit/export flows, dirty switch guard, exact independent outputs");
  }finally{await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
