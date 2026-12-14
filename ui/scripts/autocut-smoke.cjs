// Explicit generated Autocut plan through the actual existing private editor.
const assert=require("node:assert/strict");
const {execFileSync}=require("node:child_process");
const fs=require("node:fs"),os=require("node:os"),path=require("node:path"),crypto=require("node:crypto");
// Record browser process exit/stderr, not request payloads.
process.env.DEBUG=[process.env.DEBUG,"pw:browser"].filter(Boolean).join(",");
const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const base="https://127.0.0.1:8768";
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    const context=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844}});
    // Playwright httpCredentials enables Chromium Fetch interception, which
    // can materialize large request bodies in the debugger. Use preemptive
    // Basic auth only in this isolated generated-source test. The server
    // still checks the exact same auth/Origin/Host and streams all bytes.
    // No real credentials; no production auth change. Other HTTPS smoke
    // continues to exercise the actual Basic challenge via httpCredentials.
    const unauthenticated=await context.request.get(base+"/api/health");
    assert.equal(unauthenticated.status(),401);
    assert.match(unauthenticated.headers()["www-authenticate"],/^Basic /);
    await context.setExtraHTTPHeaders({Authorization:"Basic "+Buffer.from("owner:synthetic-only-not-a-real-password").toString("base64")});
    try{
      const page=await context.newPage();
      let phase="setup";
      const diagnostics=()=>{
        const files=["/sys/fs/cgroup/memory.events","/sys/fs/cgroup/memory.current","/proc/meminfo"];
        for(const p of files){try{console.error(p,fs.readFileSync(p,"utf8").split("\n").slice(0,8).join("\n"));}catch{}}
        console.error("node memory",process.memoryUsage());
      };
      page.on("crash",()=>{console.error("browser page crashed in",phase);diagnostics();});
      browser.on("disconnected",()=>{if(phase==="large intake"){console.error("browser disconnected during large intake");diagnostics();}});
      // Real protected HTTPS: generated local file -> browser blob -> explicit
      // streaming admission -> immutable receipt -> compatible local preview.
      const tmp=fs.mkdtempSync(path.join(os.tmpdir(),"arl-intake-"));
      try{
        const input=path.join(tmp,"generated.mp4");
        execFileSync("ffmpeg",["-nostdin","-v","error","-f","lavfi","-i","testsrc2=s=160x96:r=24","-t","2","-c:v","libx264","-pix_fmt","yuv420p","-movflags","+faststart",input]);
        // Valid MP4 with a standard trailing free atom: generate a sparse
        // source comparable to the reported 1271.73 MiB input, but transfer
        // and hash ALL bytes across actual localhost HTTPS. No whole-file buffer.
        const size=1280*1024**2,fd=fs.openSync(input,"r+");
        try{
          const at=fs.fstatSync(fd).size,header=Buffer.alloc(8);
          header.writeUInt32BE(size-at,0);header.write("free",4,"ascii");
          fs.writeSync(fd,header,0,8,at);fs.ftruncateSync(fd,size);
        }finally{fs.closeSync(fd);}
        const hash=crypto.createHash("sha256");
        for await(const chunk of fs.createReadStream(input))hash.update(chunk);
        const sha=hash.digest("hex");
        assert.equal(fs.statSync(input).size,size);
        const response=await page.goto(base+"/#/add");
        assert.ok(response.headers()["content-security-policy"].includes("media-src 'self' blob:;"));
        const picker=page.getByRole("region",{name:"Добавление видео"});
        await picker.getByText(/Тестовый импорт на этот компьютер/).waitFor();
        await picker.getByLabel("Выбрать видео",{exact:true}).setInputFiles(input);
        await picker.getByText(/^Предпросмотр доступен: 160×96/).waitFor();
        phase="large intake";
        console.log("UX-A2 selected 1280 MiB; starting actual authenticated upload");
        page.on("requestfailed",r=>{if(r.method()==="PUT"&&new URL(r.url()).pathname==="/api/local-intake")console.error("intake request failed",r.failure()?.errorText);});
        page.on("response",r=>{if(r.request().method()==="PUT"&&new URL(r.url()).pathname==="/api/local-intake")console.log("intake response status",r.status());});
        const card=page.getByRole("region",{name:"Добавленное видео"});
        const success=card.getByText("Видео добавлено на компьютер",{exact:true});
        const failure=picker.getByText(/^(Добавление не подтверждено|Не удалось проверить видео|Недостаточно свободного места)/);
        try{
          await picker.getByRole("button",{name:"Добавить на компьютер",exact:true}).click();
          await success.or(failure).first().waitFor({timeout:180000});
          if(!await success.isVisible())throw Error(await failure.first().textContent({timeout:1000}).catch(()=>"intake not confirmed"));
        }catch(e){
          diagnostics();
          if(!page.isClosed())console.error("intake UI",await picker.innerText({timeout:1000}).catch(()=>"unavailable"));
          throw e;
        }
        phase="receipt";
        const receipt=await page.evaluate(async()=>{const r=await fetch("/api/local-intake");return r.json();});
        assert.equal(receipt.source_sha256,sha);assert.equal(receipt.size_bytes,size);
        assert.equal(receipt.width,160);assert.match(receipt.preview_sha256,/^[a-f0-9]{64}$/);
        await page.waitForFunction(()=>{const v=document.querySelector("video[aria-label='Совместимый предпросмотр']");return v&&v.readyState>=1&&v.videoWidth>0;});
        await page.reload();await card.getByText("Видео добавлено на компьютер",{exact:true}).waitFor();
        await picker.getByRole("button",{name:"Закрыть",exact:true}).click();
        await card.getByText("Видео добавлено на компьютер",{exact:true}).waitFor();
        console.log("UX-A2 PASS: actual HTTPS 1280 MiB blob selection, streamed generated import and full SHA-256, FFmpeg probe/preview, persisted receipt and library");
      }finally{fs.rmSync(tmp,{recursive:true,force:true});}
      await page.goto(base+"/#/editor");
      const editor=page.getByRole("region",{name:"Зарегистрированный редактор"});
      const get=path=>page.evaluate(async p=>{const r=await fetch(p);if(!r.ok)throw Error(String(r.status));return r.json();},path);
      const offer=page.getByRole("region",{name:"Предложенный ролик"});
      await offer.getByRole("button",{name:"Редактировать ролик"}).waitFor();
      const proposal=await get("/api/autocut-proposal");
      assert.equal(proposal.accepted,false);
      assert.equal((await get("/api/registered-editor")).enabled,false);
      assert.equal((await get("/api/registered-export")).status,"disabled");
      const reject=await page.evaluate(async p=>{
        const r=await fetch("/api/autocut-proposal",{method:"PUT",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({label:p.label,proposal_sha256:"0".repeat(64)})});return r.status;
      },proposal);
      assert.equal(reject,409);
      assert.equal((await get("/api/autocut-proposal")).accepted,false);
      await offer.getByRole("button",{name:"Редактировать ролик"}).click();
      await editor.getByText("Тестовый ролик · готов к монтажу",{exact:true}).waitFor();
      const initial=await get("/api/registered-editor");
      assert.equal((await get("/api/autocut-proposal")).accepted,true);
      assert.equal(initial.plan_sha256,proposal.plan_sha256);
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
      const replay=await page.evaluate(async p=>{
        const r=await fetch("/api/autocut-proposal",{method:"PUT",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({label:p.label,proposal_sha256:p.proposal_sha256})});if(!r.ok)throw Error(String(r.status));return r.json();
      },proposal);
      assert.equal(replay.revision,1);assert.equal(replay.plan_sha256,edited.plan_sha256);
      const sourceUrl=s=>"/api/registered-editor/source?"+new URLSearchParams({revision:s.revision,plan_sha256:s.plan_sha256,clip_uid:s.clip_uid});
      const range=await page.evaluate(async urls=>{
        const old=await fetch(urls[0],{headers:{Range:"bytes=0-31"}});
        const current=await fetch(urls[1],{headers:{Range:"bytes=0-31"}});
        return {old:old.status,current:current.status,bytes:(await current.arrayBuffer()).byteLength};
      },[sourceUrl(initial),sourceUrl(edited)]);
      assert.deepEqual(range,{old:409,current:206,bytes:32});
      await page.reload();
      await editor.getByText(/^Ревизия: 1 ·/).waitFor();
      const preview=editor.getByRole("region",{name:"Предпросмотр сохранённого монтажа"});
      await preview.getByRole("button",{name:"Воспроизвести план",exact:true}).waitFor();
      await page.waitForFunction(()=>{const v=document.querySelector("video[aria-label='Исходник по плану']");return v&&v.readyState>=1&&v.videoWidth>0;});
      const firstWindow=edited.plan.windows[0];
      await page.waitForFunction(start=>{const v=document.querySelector("video[aria-label='Исходник по плану']");return v&&!v.seeking&&Math.abs(v.currentTime-start)<0.2;},firstWindow.source_start);
      await preview.getByRole("button",{name:"Воспроизвести план",exact:true}).click();
      await page.waitForFunction(start=>{const v=document.querySelector("video[aria-label='Исходник по плану']");return v&&!v.paused&&v.currentTime>start+0.15;},firstWindow.source_start);
      await preview.getByRole("button",{name:"Пауза",exact:true}).click();
      assert.ok(edited.plan.windows.length>1,"generated hook/body fixture required");
      const second=edited.plan.windows[1];
      const slider=preview.getByRole("slider",{name:"Позиция плана"});
      // Browser range values must be aligned with the actual 0.01 s step.
      const roundStep=t=>Math.round(t*100)/100;
      const sourceAt=(w,t)=>w.source_start+(t-w.plan_start)*(w.source_end-w.source_start)/(w.plan_end-w.plan_start);
      const seekAndCheck=async (w,t)=>{
        const position=roundStep(t);
        await slider.fill(String(position));
        await page.waitForFunction(target=>{const v=document.querySelector("video[aria-label='Исходник по плану']");return v&&!v.seeking&&Math.abs(v.currentTime-target)<0.25;},sourceAt(w,position));
      };
      await seekAndCheck(second,second.plan_start+0.2);
      // Verify a natural hook->body jump, not only direct seeking.
      await seekAndCheck(firstWindow,firstWindow.plan_end-0.35);
      await preview.getByRole("button",{name:"Воспроизвести план",exact:true}).click();
      await page.waitForFunction(w=>{const v=document.querySelector("video[aria-label='Исходник по плану']");return v&&!v.paused&&!v.seeking&&v.currentTime>=w.source_start&&v.currentTime<w.source_start+1;},second,{timeout:10000});
      // Leave source playing: starting the export must pause it.
      console.log("WORK-04A/B PASS: explicit exact proposal acceptance, replay, current revision source ranges and window preview");
      const exp=editor.getByRole("region",{name:"Тестовый экспорт"});
      await exp.getByRole("button",{name:"Запустить рендер ревизии 1",exact:true}).click();
      await preview.getByRole("button",{name:"Воспроизвести план",exact:true}).waitFor();
      await page.waitForFunction(()=>document.querySelector("video[aria-label='Исходник по плану']").paused);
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
      // Real media elements, both directions, without advancing the editor revision.
      const output=exp.getByLabel("Готовый тестовый MP4");
      const source=preview.getByLabel("Исходник по плану");
      // Start away from a window boundary; still exercise real playback,
      // not merely paused flags from a pending seek.
      await seekAndCheck(second,second.plan_start+0.2);
      const startPreview=async()=>{
        await preview.getByRole("button",{name:"Воспроизвести план",exact:true}).click();
        await page.waitForFunction(()=>{const v=document.querySelector("video[aria-label='Исходник по плану']");return v&&!v.paused&&!v.seeking&&v.readyState>=2;});
      };
      const assertOwner=async (owner)=>{
        try{
          await page.waitForFunction(want=>{
            const p=document.querySelector("video[aria-label='Исходник по плану']");
            const o=document.querySelector("video[aria-label='Готовый тестовый MP4']");
            return p&&o&&(want==="output"?p.paused&&!o.paused:!p.paused&&o.paused);
          },owner,{timeout:5000});
          // Check again after queued media events have had time to run.
          await page.waitForTimeout(250);
          assert.equal(await source.evaluate(v=>v.paused),owner==="output");
          assert.equal(await output.evaluate(v=>v.paused),owner!=="output");
        }catch(e){
          console.error("Playback arbitration state",owner,await page.locator("video").evaluateAll(vs=>vs.map(v=>({label:v.getAttribute("aria-label"),paused:v.paused,seeking:v.seeking,time:v.currentTime,ready:v.readyState,ended:v.ended}))));
          throw e;
        }
      };
      await startPreview();
      await output.evaluate(v=>v.play());
      await assertOwner("output");
      await startPreview();
      await assertOwner("preview");
      await preview.getByRole("button",{name:"Пауза",exact:true}).click();
      assert.equal((await get("/api/registered-editor")).plan_sha256,edited.plan_sha256);
      console.log("R04-01 PASS: export start pauses preview; mutual playback arbitration");
      const stale=await page.evaluate(async hash=>{const r=await fetch("/api/registered-export/artifact?artifact="+hash,{headers:{Range:"bytes=0-31"}});return r.status;},"0".repeat(64));
      assert.equal(stale,409);
      console.log("WORK-03 PASS: actual Autocut plan edited in HTTPS UI, saved revision rendered as decoded MP4");
      console.log("WORK-04C PASS: generated proposal approval -> saved edit -> source-window preview -> validated MP4");
    }finally{await context.close();}
  }finally{await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
