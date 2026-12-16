// Real FastAPI + synthetic HTTPS, no network proxy, owner files, or real credentials.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.ARL_PLAYWRIGHT || "playwright");
const base = "https://127.0.0.1:8766";
async function main() {
  const browser = await chromium.launch({channel:"chrome",headless:true});
  try {
    const anonymous = await browser.newContext({ignoreHTTPSErrors:true});
    const denied = await anonymous.request.get(base+"/api/media/DEMO/r01", {headers:{Range:"bytes=0-1"}});
    assert.equal(denied.status(),401);
    await anonymous.close();
    const context = await browser.newContext({ignoreHTTPSErrors:true,
      httpCredentials:{username:"owner",password:"synthetic-only-not-a-real-password"}});
    try {
      const page = await context.newPage();
      await page.goto(base+"/#/");
      await page.getByText("Защищённое подключение",{exact:true}).waitFor();
      await page.locator(".source-row").first().waitFor();
      const results = await page.evaluate(async () => {
        const get = async path => {
          const r = await fetch(path);
          if (!r.ok) throw Error("GET "+r.status);
          return r.json();
        };
        const put = async (path, body) => {
          const r = await fetch(path,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
          if (!r.ok) throw Error("PUT "+r.status);
          return r.json();
        };
        const review = "/api/reviews/DEMO/r01";
        const s = await get(review);
        const saved = await put(review,{request_id:crypto.randomUUID(),artifact_sha256:s.artifact_sha256,
          base_revision:null,verdict:"keep",comment:"synthetic",position_s:0});
        const pair="/api/comparisons/DEMO/r01?left=&right=_gate/b";
        const p=await get(pair);
        const choice=await put(pair,{request_id:crypto.randomUUID(),left_sha256:p.left_sha256,
          right_sha256:p.right_sha256,base_revision:null,winner:"_gate/b",comment:"synthetic"});
        const media=await fetch("/api/media/DEMO/r01?artifact="+s.artifact_sha256,{headers:{Range:"bytes=2-5"}});
        return {verdict:saved.current.verdict,winner:choice.current.winner,status:media.status,bytes:await media.text(),cache:media.headers.get("cache-control")};
      });
      assert.deepEqual(results,{verdict:"keep",winner:"_gate/b",status:206,bytes:"2345",cache:"no-store, private"});
      console.log("PASS authenticated HTTPS browser, review/comparison writes and private media range");
      await page.setViewportSize({width:390,height:844});
      await page.goto(base+"/#/editor");
      const editor=page.getByRole("region",{name:"Зарегистрированный редактор"});
      // REV-01: protect app navigation, direct hash changes, and unload.
      await editor.getByRole("button",{name:"Превет",exact:true}).click();
      await editor.getByLabel("Исправить написание").fill("Черновик");
      const leave=editor.getByRole("region",{name:"Несохранённая правка"});
      await page.getByRole("button",{name:"К моим видео",exact:true}).click();
      await leave.waitFor();
      assert.equal(await page.evaluate(()=>location.hash),"#/editor");
      await leave.getByRole("button",{name:"Остаться",exact:true}).click();
      assert.equal(await editor.getByLabel("Исправить написание").inputValue(),"Черновик");
      await page.getByRole("button",{name:"Добавить видео",exact:true}).click();
      await leave.waitFor();
      assert.equal(await page.evaluate(()=>location.hash),"#/editor");
      await leave.getByRole("button",{name:"Остаться",exact:true}).click();
      assert.equal(await editor.getByLabel("Исправить написание").inputValue(),"Черновик");
      await page.evaluate(()=>{location.hash="#/jobs";});
      await leave.waitFor();
      assert.equal(await page.evaluate(()=>location.hash),"#/editor");
      assert.equal(await page.evaluate(()=>{const e=new Event("beforeunload",{cancelable:true});window.dispatchEvent(e);return e.defaultPrevented;}),true);
      await leave.getByRole("button",{name:"Отбросить и выйти",exact:true}).click();
      await page.waitForURL(/#\/jobs$/);
      await editor.waitFor({state:"detached"});
      await page.evaluate(()=>{location.hash="#/editor";});
      await editor.getByRole("button",{name:"Превет",exact:true}).waitFor();
      assert.equal(await editor.getByLabel("Исправить написание").count(),0);
      await editor.getByRole("button",{name:"Превет",exact:true}).click();
      await editor.getByLabel("Исправить написание").fill("Привет");
      await page.getByRole("button",{name:"К моим видео",exact:true}).click();
      await leave.getByRole("button",{name:"Сохранить и выйти",exact:true}).click();
      await page.waitForURL(/#\/$/);
      await editor.waitFor({state:"detached"});
      await page.evaluate(()=>{location.hash="#/editor";});
      await editor.getByRole("button",{name:"Привет",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Отменить правку"}).click();
      await editor.getByRole("button",{name:"Превет",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Повторить правку"}).click();
      await editor.getByRole("button",{name:"Привет",exact:true}).waitFor();
      await page.reload();
      await editor.getByRole("button",{name:"Привет",exact:true}).waitFor();
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
      console.log("INT-05C PASS: actual HTTPS registered plan, mobile edit/undo/redo/reload");
      await editor.getByRole("button",{name:"Удалить фрагмент 2"}).click();
      await editor.getByRole("button",{name:"снова",exact:true}).waitFor({state:"detached"});
      await editor.getByRole("button",{name:"Отменить правку"}).click();
      await editor.getByRole("button",{name:"снова",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Отменить правку"}).click();
      await editor.getByRole("button",{name:"Превет",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Повторить правку"}).click();
      await editor.getByRole("button",{name:"Привет",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Повторить правку"}).click();
      await editor.getByRole("button",{name:"снова",exact:true}).waitFor({state:"detached"});
      await page.reload();
      await editor.getByRole("button",{name:"Привет",exact:true}).waitFor();
      assert.equal(await editor.getByRole("button",{name:"снова",exact:true}).count(),0);
      console.log("INT-08D PASS: shared text/cut undo redo and reload");
      const exp=editor.getByRole("region",{name:"Пакетный экспорт"});
      const selector=editor.getByRole("group",{name:"Выбор клипа"});
      const clip1=selector.getByRole("button",{name:"Клип 1",exact:true});
      const clip2=selector.getByRole("button",{name:"Клип 2",exact:true});
      const box1=exp.getByRole("checkbox",{name:"Клип 1"});
      const box2=exp.getByRole("checkbox",{name:"Клип 2"});
      await box1.check();
      const beforeSwitch=await page.evaluate(async()=>await (await fetch("/api/registered-editor")).json());
      // A deliberately delayed view request must not allow a competing switch.
      let releaseGet,arriveGet,finishGet,startedGet=false;
      const getFinished=new Promise(resolve=>{finishGet=resolve;});
      const getGate=new Promise(resolve=>{releaseGet=resolve;});
      const getArrived=new Promise(resolve=>{arriveGet=resolve;});
      const getPattern=/\/api\/registered-editor\?clip_uid=/;
      const delayedGet=async route=>{startedGet=true;arriveGet();try{await getGate;await route.continue();}finally{finishGet();}};
      await page.route(getPattern,delayedGet);
      try{
        await clip2.click();
        await Promise.race([getArrived,new Promise((_,reject)=>setTimeout(()=>reject(Error("delayed clip GET missing")),5000))]);
        assert.equal(await clip1.isDisabled(),true);
        assert.equal(await box1.isChecked(),true);
      }finally{releaseGet();if(startedGet)await getFinished;await page.unroute(getPattern,delayedGet);}
      await editor.getByRole("button",{name:"Втарой",exact:true}).waitFor();
      assert.equal(await clip2.getAttribute("aria-pressed"),"true");
      assert.equal(await box1.isChecked(),true);
      const afterSwitch=await page.evaluate(async()=>await (await fetch("/api/registered-editor")).json());
      assert.equal(afterSwitch.revision,beforeSwitch.revision);
      assert.equal(afterSwitch.plan_sha256,beforeSwitch.plan_sha256);
      await page.setViewportSize({width:360,height:800});
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
      await editor.getByRole("button",{name:"Втарой",exact:true}).click();
      await editor.getByLabel("Исправить написание").fill("Второй");
      assert.equal(await clip1.isDisabled(),true);
      assert.equal(await box2.isDisabled(),true);
      await editor.getByRole("button",{name:"Отбросить правку"}).click();
      assert.equal(await box1.isChecked(),true);
      await editor.getByRole("button",{name:"Втарой",exact:true}).click();
      await editor.getByLabel("Исправить написание").fill("Второй");
      let releasePut,arrivePut,finishPut,startedPut=false;
      const putFinished=new Promise(resolve=>{finishPut=resolve;});
      const putGate=new Promise(resolve=>{releasePut=resolve;});
      const putArrived=new Promise(resolve=>{arrivePut=resolve;});
      const putPattern=/\/api\/registered-editor$/;
      let lostBody;
      const delayedPut=async route=>{
        if(route.request().method()!=="PUT"){await route.continue();return;}
        startedPut=true;lostBody=route.request().postDataJSON();arrivePut();
        try{await putGate;const committed=await route.fetch();assert.equal(committed.status(),200);await route.abort("failed");}
        finally{finishPut();}
      };
      await page.route(putPattern,delayedPut);
      try{
        await editor.getByRole("button",{name:"Сохранить слово"}).click();
        await Promise.race([putArrived,new Promise((_,reject)=>setTimeout(()=>reject(Error("delayed edit PUT missing")),5000))]);
        assert.equal(await clip1.isDisabled(),true);
        assert.equal(await editor.getByRole("button",{name:"Отменить правку"}).isDisabled(),true);
        await page.getByRole("button",{name:"К моим видео",exact:true}).click();
        await editor.getByText(/Переход заблокирован/).waitFor();
        assert.equal(await page.evaluate(()=>location.hash),"#/editor");
      }finally{releasePut();if(startedPut)await putFinished;await page.unroute(putPattern,delayedPut);}
      await editor.getByRole("button",{name:"Повторить сохранение",exact:true}).waitFor();
      await page.evaluate(()=>{location.hash="#/settings";});
      await page.waitForFunction(()=>location.hash==="#/editor");
      await editor.getByText(/Переход заблокирован/).waitFor();
      const committedState=await page.evaluate(async()=>await (await fetch("/api/registered-editor")).json());
      assert.equal(committedState.revision,afterSwitch.revision+1);
      const replay=page.waitForRequest(req=>req.url().endsWith("/api/registered-editor")&&req.method()==="PUT");
      await editor.getByRole("button",{name:"Повторить сохранение",exact:true}).click();
      assert.deepEqual((await replay).postDataJSON(),lostBody);
      await editor.getByRole("button",{name:"Второй",exact:true}).waitFor();
      const replayedState=await page.evaluate(async()=>await (await fetch("/api/registered-editor")).json());
      assert.equal(replayedState.revision,committedState.revision);
      assert.equal(replayedState.plan_sha256,committedState.plan_sha256);
      console.log("REV-01 PASS: dirty navigation save/discard/stay, unload warning, lost committed reply and exact replay");
      await editor.getByRole("button",{name:"Удалить фрагмент 2"}).click();
      await editor.getByRole("button",{name:"конец",exact:true}).waitFor({state:"detached"});
      await clip1.click();
      await editor.getByRole("button",{name:"Привет",exact:true}).waitFor();
      await editor.getByText("Отмена: Клип 2 · Удалён фрагмент 2",{exact:true}).waitFor();
      await editor.getByRole("button",{name:"Отменить правку"}).click();
      await editor.getByRole("button",{name:"конец",exact:true}).waitFor();
      assert.equal(await clip2.getAttribute("aria-pressed"),"true");
      await editor.getByRole("button",{name:"Отменить правку"}).click();
      await editor.getByRole("button",{name:"Втарой",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Повторить правку"}).click();
      await editor.getByRole("button",{name:"Второй",exact:true}).waitFor();
      await editor.getByRole("button",{name:"Повторить правку"}).click();
      await editor.getByRole("button",{name:"конец",exact:true}).waitFor({state:"detached"});
      await editor.getByRole("button",{name:"Отменить правку"}).click();
      await editor.getByRole("button",{name:"конец",exact:true}).waitFor();
      await clip1.click();
      await editor.getByRole("button",{name:"Привет",exact:true}).click();
      await editor.getByLabel("Исправить написание").fill("Здравствуй");
      await editor.getByRole("button",{name:"Сохранить слово"}).click();
      await editor.getByRole("button",{name:"Здравствуй",exact:true}).waitFor();
      assert.equal(await editor.getByRole("button",{name:"Повторить правку"}).isDisabled(),true);
      await page.reload();
      await editor.getByRole("button",{name:"Здравствуй",exact:true}).waitFor();
      await clip2.click();
      await editor.getByRole("button",{name:"Второй",exact:true}).waitFor();
      const finalRevision=await page.evaluate(async()=>(await (await fetch("/api/registered-editor")).json()).revision);
      await box1.check();
      await box2.check();
      console.log("INT-09A-C PASS: multi-clip selection, protected draft, serialized requests, global history and branch");
      const accepted=page.waitForResponse(r=>r.url().endsWith("/api/registered-batch")&&r.request().method()==="PUT");
      await exp.getByRole("button",{name:"Запустить пакет (2)"}).click();
      const admission=await accepted;
      assert.equal(admission.status(),200);
      assert.deepEqual((await admission.json()).map(x=>x.status),["queued","queued"]);
      await page.reload();
      try{
        await exp.getByRole("link",{name:"Скачать клип 2"}).waitFor({timeout:90000});
      }catch(error){
        const diagnostic=await page.evaluate(async()=>{
          const r=await fetch("/api/registered-batch");
          return {http:r.status,rows:await r.json()};
        }).catch(()=>({unavailable:true}));
        console.error("Synthetic batch diagnostic",JSON.stringify(diagnostic));
        throw error;
      }
      const artifacts=await page.evaluate(async()=>{
        const rows=await (await fetch("/api/registered-batch")).json();
        return await Promise.all(rows.map(async s=>{
          const r=await fetch("/api/registered-batch/artifact?artifact="+s.artifact_sha256+"&op_id="+s.op_id,{headers:{Range:"bytes=0-31"}});
          return {status:s.status,rev:s.editor_revision,hash:s.artifact_sha256,code:r.status,length:(await r.arrayBuffer()).byteLength};
        }));
      });
      assert.equal(artifacts.length,2);
      for(const a of artifacts){assert.equal(a.status,"success");assert.equal(a.rev,finalRevision);assert.match(a.hash,/^[a-f0-9]{64}$/);assert.equal(a.code,206);assert.equal(a.length,32);}
      assert.notEqual(artifacts[0].hash,artifacts[1].hash);
      await exp.getByRole("button",{name:"Смотреть клип 1",exact:true}).click();
      const rendered=exp.getByLabel("Готовый MP4 клип 1",{exact:true});
      await rendered.waitFor();
      await page.waitForFunction(()=>{const v=document.querySelector("video[aria-label='Готовый MP4 клип 1']");return v&&v.readyState>=1&&v.videoWidth===360&&v.videoHeight===640;},{},{timeout:20000});
      await exp.getByRole("button",{name:"Смотреть клип 2",exact:true}).click();
      assert.equal(await rendered.count(),0);
      await exp.getByLabel("Готовый MP4 клип 2",{exact:true}).waitFor();
      console.log("PASS actual frozen MP4 review, one video player, exact artifact");
      await page.reload();
      await exp.getByRole("link",{name:"Скачать клип 2"}).waitFor();
      assert.equal(await exp.getByRole("button",{name:/Запустить пакет/}).count(),0);
      console.log("INT-08B/C PASS: HTTPS selected two clips, atomic admission, independent worker, two validated MP4s and reload");
    } finally { await context.close(); }
  } finally { await browser.close(); }
}
main().catch(e=>{console.error(e);process.exitCode=1;});
