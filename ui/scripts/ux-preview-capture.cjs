const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const fs=require("node:fs"),path=require("node:path");
const output=process.argv[2];if(!output)throw Error("output directory required");
fs.mkdirSync(output,{recursive:true});
const base="http://127.0.0.1:4178";
const shots=[];
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    for(const width of [390,1280]){
      const ctx=await browser.newContext({viewport:{width,height:width===390?844:900},hasTouch:width===390,deviceScaleFactor:1,colorScheme:"light"});
      try{
        const page=await ctx.newPage();
        async function shot(key,title,locator){
          const filename=width+"-"+key+".png";
          if(locator){await locator.scrollIntoViewIfNeeded();await locator.screenshot({path:path.join(output,filename),animations:"disabled",timeout:15000});}
          else await page.screenshot({path:path.join(output,filename),animations:"disabled",fullPage:true});
          shots.push({filename,title,width});
        }
        await page.goto(base+"/#/");
        await page.locator(".source-row").first().waitFor();
        const cut=page.getByRole("region",{name:"Демонстрационная нарезка предложений"});
        await cut.locator("video.cut-preview-video").waitFor();
        await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.readyState>=1);
        await shot("01-projects","Проекты: полный экран и встроенные демонстрации");
        await shot("02-editor","Редактор монтажа: все текущие инструменты",cut);
        await shot("03-video","Предпросмотр видео",cut.locator(".framing-preview"));
        await page.locator(".source-name button").first().click();
        await page.getByRole("button",{name:"Смотреть по порядку"}).waitFor();
        await shot("04-clips","Клипы проекта");
        await page.getByRole("button",{name:"Смотреть по порядку"}).click();
        await page.locator(".review-video").waitFor();
        await shot("05-review","Просмотр и оценка клипа");
        await page.getByRole("button",{name:"Сравнить варианты",exact:true}).click();
        await page.getByRole("button",{name:"Выбрать Б",exact:true}).waitFor();
        await shot("06-compare","Сравнение вариантов");
        await page.getByRole("button",{name:"Задания",exact:true}).click();
        await page.getByLabel("Тестовый исполнитель").selectOption("mobile");
        // Seed visible queue only once; the demo server is memory-only.
        if(width===390){
          await page.getByRole("button",{name:"Создать тестовое задание",exact:true}).click();
          await page.getByText("Телефон · В очереди",{exact:true}).waitFor();
        }
        await shot("07-jobs","Тестовая очередь заданий");
        await page.getByRole("button",{name:/Экспорт/}).click();
        await page.getByRole("radio",{name:/На телефоне/}).check();
        await page.getByText("Подключённых исполнителей нет",{exact:true}).waitFor();
        await page.getByText("Модули автомонтажа",{exact:true}).waitFor();
        await shot("08-export","Экспорт и настройки");
      }finally{await ctx.close();}
    }
  }finally{await browser.close();}
  const gallery='<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Autoreels — обзор UI</title><style>body{font:16px system-ui;max-width:1180px;margin:32px auto;padding:0 20px;background:#f7f8fa;color:#19212b}a{color:#1766c5}article{background:white;border:1px solid #ddd;border-radius:12px;padding:18px;margin:16px 0}img{max-width:100%;height:auto;border:1px solid #ddd}h1{font-size:26px}h2{font-size:18px}nav{display:flex;flex-wrap:wrap;gap:12px}</style><h1>Autoreels — фактический интерфейс</h1><p>Сборка React из текущего main, тестовый API и синтетические материалы. Снимки без визуальных изменений. Разрешение 390 и 1280 px. Для полного размера откройте PNG.</p><nav>'+shots.map(s=>'<a href="#'+s.filename+'">'+s.width+' · '+s.title+'</a>').join("")+'</nav>'+shots.map(s=>'<article id="'+s.filename+'"><h2>'+s.width+' px · '+s.title+'</h2><a href="'+s.filename+'"><img loading="lazy" src="'+s.filename+'" alt="'+s.title+'"></a></article>').join("")+'</html>';
  fs.writeFileSync(path.join(output,"index.html"),gallery);
  console.log("UX snapshot count:",shots.length);
}
main().catch(e=>{console.error(e);process.exitCode=1;});
