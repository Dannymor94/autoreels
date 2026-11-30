const {chromium}=require(process.env.ARL_PLAYWRIGHT||"playwright");
const fs=require("node:fs"),path=require("node:path");
const output=process.argv[2];if(!output)throw Error("output directory required");
fs.mkdirSync(output,{recursive:true});
const base="http://127.0.0.1:4178";
const shots=[];
async function main(){
  const browser=await chromium.launch({channel:"chrome",headless:true});
  try{
    for(const width of [390,1440]){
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
        await shot("01-projects","Проекты: тёмная тема");
        await page.getByLabel("Тема оформления").selectOption("light");
        await shot("02-light","Проекты: светлая тема");
        await page.getByLabel("Тема оформления").selectOption("dark");
        await page.getByRole("button",{name:"Открыть деморедактор",exact:true}).click();
        const cut=page.getByRole("region",{name:"Демонстрационная нарезка предложений"});
        await cut.locator("video.cut-preview-video").waitFor();
        await page.waitForFunction(()=>document.querySelector(".cut-preview-video")?.readyState>=1);
        await shot("03-editor","Рабочая область монтажа");
        await cut.getByRole("button",{name:"На весь экран",exact:true}).click();
        await shot("04-focus","Полноэкранный редактор");
        await cut.getByRole("button",{name:"Работа с текстом",exact:true}).click();
        await cut.getByRole("region",{name:"Текст текущей нарезки"}).waitFor();
        await shot("05-text","Монтаж по тексту");
        await cut.getByRole("button",{name:"Выйти из полноэкранного режима",exact:true}).click();
        await cut.getByRole("button",{name:"Работа с текстом",exact:true}).click();
        await cut.getByRole("button",{name:"Перейти к настройкам экспорта",exact:true}).click();
        await page.getByText("Ревизия подтверждена.",{exact:true}).waitFor();
        await page.getByRole("radio",{name:/На телефоне/}).check();
        await shot("06-export","Экспорт выбранного монтажа");
        if(width===390){
          const exp=page.getByRole("region",{name:"Экспорт сохранённой тестовой нарезки"});
          await exp.getByRole("button",{name:"Сформировать MP4 этой ревизии",exact:true}).click();
          await exp.getByText("Тестовый MP4 сформирован.",{exact:true}).waitFor({timeout:40000});
          const [download]=await Promise.all([page.waitForEvent("download"),exp.getByRole("link",{name:"Скачать MP4 этой ревизии",exact:true}).click()]);
          const file=path.join(output,"synthetic-export.mp4");await download.saveAs(file);
          const bytes=fs.readFileSync(file);
          if(bytes.length<100||bytes.subarray(4,8).toString()!=="ftyp")throw Error("Invalid exported MP4");
          await shot("07-result","Готовый тестовый MP4");
          console.log("PASS portable demo actual browser MP4 download");
        }
        await page.getByRole("button",{name:"Задания",exact:true}).click();
        if(width===390){
          await page.getByRole("button",{name:"Новое тестовое задание",exact:true}).click();
          await page.getByLabel("Тестовый исполнитель").selectOption("mobile");
          await page.getByRole("button",{name:"Создать тестовое задание",exact:true}).click();
          await page.getByText("Телефон · В очереди",{exact:true}).waitFor();
          await page.getByRole("button",{name:"Скрыть тестовые настройки",exact:true}).click();
        }
        await shot("08-jobs","Очередь заданий");
        await page.getByRole("button",{name:"Проекты",exact:true}).click();
        await page.locator(".source-name button").first().click();
        await page.getByRole("button",{name:"Смотреть по порядку"}).waitFor();
        await shot("09-clips","Клипы проекта");
        await page.getByRole("button",{name:"Смотреть по порядку"}).click();
        await page.locator(".review-video").waitFor();
        await shot("10-review","Просмотр и оценка клипа");
      }finally{await ctx.close();}
    }
  }finally{await browser.close();}
  const gallery='<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Autoreels — обзор UI</title><style>body{font:16px system-ui;max-width:1180px;margin:32px auto;padding:0 20px;background:#f7f8fa;color:#19212b}a{color:#1766c5}article{background:white;border:1px solid #ddd;border-radius:12px;padding:18px;margin:16px 0}img{max-width:100%;height:auto;border:1px solid #ddd}h1{font-size:26px}h2{font-size:18px}nav{display:flex;flex-wrap:wrap;gap:12px}</style><h1>Autoreels — фактический интерфейс</h1><p>Сборка React UI V2 из проверяемой ветки, тестовый API и синтетические материалы. Снимки без визуальных изменений. Разрешение 390 и 1440 px. Для полного размера откройте PNG.</p><nav>'+shots.map(s=>'<a href="#'+s.filename+'">'+s.width+' · '+s.title+'</a>').join("")+'</nav>'+shots.map(s=>'<article id="'+s.filename+'"><h2>'+s.width+' px · '+s.title+'</h2><a href="'+s.filename+'"><img loading="lazy" src="'+s.filename+'" alt="'+s.title+'"></a></article>').join("")+'</html>';
  fs.writeFileSync(path.join(output,"index.html"),gallery);
  console.log("UX snapshot count:",shots.length);
}
main().catch(e=>{console.error(e);process.exitCode=1;});
