// D3B: actual HTTPS browser admission, two distinct originals with same filename.
const assert=require("node:assert/strict");
const fs=require("node:fs"),os=require("node:os"),path=require("node:path");
const {spawnSync}=require("node:child_process");
const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const base="https://127.0.0.1:8768";
async function main(){
  const tmp=fs.mkdtempSync(path.join(os.tmpdir(),"arl-library-"));
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    const files=[440,660].map(freq=>{
      const dir=path.join(tmp,String(freq));fs.mkdirSync(dir);
      const file=path.join(dir,"same-name.mp4");
      const r=spawnSync("ffmpeg",["-v","error","-nostdin","-f","lavfi","-i","testsrc2=s=160x120:r=24:d=2",
        "-f","lavfi","-i","sine=frequency="+freq+":sample_rate=48000:duration=2",
        "-c:v","libx264","-threads","2","-preset","ultrafast","-pix_fmt","yuv420p","-c:a","aac","-shortest",file]);
      assert.equal(r.status,0,String(r.stderr));return file;
    });
    const ctx=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844}});
    assert.equal((await ctx.request.get(base+"/api/local-library")).status(),401);
    await ctx.setExtraHTTPHeaders({Authorization:"Basic "+Buffer.from("owner:synthetic-only-not-a-real-password").toString("base64")});
    const page=await ctx.newPage();
    await page.goto(base+"/#/");
    const region=page.getByRole("region",{name:"Локальная библиотека"});
    const get=async p=>{const r=await ctx.request.get(base+p);assert.equal(r.status(),200,await r.text());return r.json();};
    assert.deepEqual(await get("/api/local-library"),[]);
    const uploaded=[];
    for(const file of files){
      await page.getByRole("button",{name:"Добавить видео",exact:true}).click();
      const wizard=page.getByRole("region",{name:"Добавление видео"});
      await wizard.getByLabel("Выбрать видео").setInputFiles(file);
      const [response]=await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname==="/api/local-intake"&&r.request().method()==="PUT"),
        wizard.getByRole("button",{name:"Добавить на компьютер"}).click()
      ]);
      // Navigation after the successful PUT can evict Chromium's cached
      // response body. The durable receipt is the authoritative recovery path.
      assert.equal(response.status(),200,"Library upload rejected");
      const rid=new URL(response.url()).searchParams.get("request_id");
      assert.ok(rid);
      await region.getByRole("heading",{name:"Добавленные видео · "+(uploaded.length+1),exact:true}).waitFor();
      const matches=await get("/api/local-library?"+new URLSearchParams({request_id:rid}));
      assert.equal(matches.length,1);
      const item=matches[0];
      assert.equal(item.filename,"same-name.mp4");
      assert.equal(item.size_bytes,fs.statSync(file).size);
      assert.equal(item.source_sha256,require("node:crypto").createHash("sha256").update(fs.readFileSync(file)).digest("hex"));
      assert.ok(item.source_id&&item.preview_sha256);
      uploaded.push(item);
      assert.equal((await get("/api/local-library")).length,uploaded.length);
    }
    assert.notEqual(uploaded[0].source_id,uploaded[1].source_id);
    assert.notEqual(uploaded[0].source_sha256,uploaded[1].source_sha256);
    await page.reload();
    await region.getByRole("heading",{name:"Добавленные видео · 2",exact:true}).waitFor();
    assert.equal(await region.getByRole("heading",{name:"same-name.mp4",exact:true}).count(),2);
    const items=await get("/api/local-library");
    for(let i=0;i<items.length;i++){
      const item=items[i];
      // Select by the persisted list order, not filename; validate the URL's exact identity.
      await region.locator("li").nth(i).getByRole("button",{name:"Открыть видео",exact:true}).click();
      const video=region.getByLabel("Совместимый предпросмотр");
      const url=await video.getAttribute("src");
      const q=new URL(url,base).searchParams;
      assert.equal(q.get("source_id"),item.source_id);
      assert.equal(q.get("source_sha256"),item.source_sha256);
      assert.equal(q.get("sha256"),item.preview_sha256);
      const range=await ctx.request.get(base+url,{headers:{Range:"bytes=0-31"}});
      assert.equal(range.status(),206);assert.equal((await range.body()).length,32);
      q.set("source_sha256",items[1-i].source_sha256);
      assert.equal((await ctx.request.get(base+"/api/local-library/preview?"+q)).status(),409);
      await region.getByRole("button",{name:"Закрыть предпросмотр"}).click();
    }
    assert.equal((await ctx.request.get(base+"/api/local-analysis")).status(),404);
    assert.equal((await get("/api/registered-editor")).enabled,false);
    console.log("UX-D3B PASS: two actual HTTPS browser uploads, same name, separate cards, exact preview and reload");
    // No controls are provisioned in this storage-only profile. Exact
    // editor deep links must use scoped requests and never fall back to
    // another or unscoped synthetic editor.
    for(const item of items){
      const expected="/api/registered-editor";
      const query=new URLSearchParams({source_id:item.source_id,source_sha256:item.source_sha256});
      const [response]=await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname===expected&&new URL(r.url()).searchParams.get("source_id")===item.source_id),
        page.goto(base+"/#/editor/"+item.source_id+"/"+item.source_sha256)
      ]);
      assert.equal(new URL(response.url()).search, "?"+query);
      assert.equal(response.status(),404);
      await page.getByText("Рабочий тестовый план недоступен.",{exact:false}).waitFor();
      assert.equal(await page.getByRole("region",{name:"Зарегистрированный редактор"}).count(),0);
    }
    await page.goto(base+"/#/editor/"+items[0].source_id+"/"+items[1].source_sha256);
    await page.getByText("Видео с этой идентичностью недоступно.",{exact:true}).waitFor();
    console.log("UX-D3C-C2-ROUTE PASS: two source-bound editor deep links, no unscoped fallback or cross-source match");
  }finally{await browser.close();fs.rmSync(tmp,{recursive:true,force:true});}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
