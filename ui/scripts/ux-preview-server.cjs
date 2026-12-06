// Local synthetic UX review only. No installed dependencies, owner paths,
// external listeners, filesystem writes, credential access, or real backend.
const http=require("node:http");
const fs=require("node:fs");
const path=require("node:path");
const {mock}=require("./browser-smoke.cjs");
const PORT=4178,ORIGIN="http://127.0.0.1:"+PORT;
const root=path.join(__dirname,"dist");
const MIME={".html":"text/html; charset=utf-8",".js":"text/javascript; charset=utf-8",".css":"text/css; charset=utf-8",".png":"image/png",".mp4":"video/mp4",".wav":"audio/wav",".svg":"image/svg+xml",".ico":"image/x-icon",".woff2":"font/woff2",".json":"application/json"};
const files=new Map();
function readDir(dir,prefix=""){
  for(const entry of fs.readdirSync(dir,{withFileTypes:true})){
    if(entry.isSymbolicLink())throw Error("Unexpected link in demo bundle");
    const file=path.join(dir,entry.name),key=prefix+"/"+entry.name;
    if(entry.isDirectory())readDir(file,key);
    else if(entry.isFile()&&MIME[path.extname(file)])files.set(key,{bytes:fs.readFileSync(file),type:MIME[path.extname(file)]});
  }
}
readDir(root);files.set("/",files.get("/index.html"));
function reply(res,status,body="",headers={}){
  res.writeHead(status,{"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer","Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",...headers});
  res.end(body);
}
function payload(req){
  return new Promise((resolve,reject)=>{
    const chunks=[];let size=0;
    req.on("data",chunk=>{size+=chunk.length;if(size>16384){reject(Error("limit"));req.destroy();}else chunks.push(chunk);});
    req.on("end",()=>{try{resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));}catch(e){reject(e);}});
    req.on("error",reject);
  });
}
async function main(){
  let handle;
  await mock({route:async(pattern,handler)=>{handle=handler;}},"normal",true);
  const server=http.createServer(async(req,res)=>{
    try{
      if(req.headers.host!=="127.0.0.1:"+PORT||!req.url?.startsWith("/")||req.url.startsWith("//")||
         (req.headers.origin&&req.headers.origin!==ORIGIN))return reply(res,403,"Local demo only");
      const u=new URL(req.url,ORIGIN);
      if(u.origin!==ORIGIN)return reply(res,403);
      if(u.pathname.startsWith("/api/")){
        if(!["GET","PUT"].includes(req.method))return reply(res,405);
        let body;
        if(req.method==="PUT"){
          if(req.headers.origin!==ORIGIN||!String(req.headers["content-type"]).startsWith("application/json"))return reply(res,403);
          body=await payload(req);
        }
        await handle({request:()=>({url:()=>u.href,method:()=>req.method,headers:()=>req.headers,postDataJSON:()=>body}),
          fulfill:async(options)=>{
            const headers=options.headers??{};
            if(options.json!==undefined)reply(res,options.status??200,JSON.stringify(options.json),{"Content-Type":"application/json; charset=utf-8",...headers});
            else reply(res,options.status??200,options.body??"",{"Content-Type":options.contentType??"text/plain; charset=utf-8",...headers});
          }});
        return;
      }
      if(!["GET","HEAD"].includes(req.method))return reply(res,405);
      const item=files.get(u.pathname);
      if(!item)return reply(res,404);
      // Static local media supports range seeks; never map URL paths to disk.
      const range=req.headers.range;
      if(range&&item.type.startsWith("video/")){
        const match=/^bytes=(\d+)-(\d*)$/.exec(range);
        if(!match)return reply(res,416,"",{"Content-Range":"bytes */"+item.bytes.length});
        const start=Number(match[1]),end=match[2]?Math.min(Number(match[2]),item.bytes.length-1):item.bytes.length-1;
        if(start>end||start>=item.bytes.length)return reply(res,416,"",{"Content-Range":"bytes */"+item.bytes.length});
        const bytes=item.bytes.subarray(start,end+1);
        return reply(res,206,req.method==="HEAD"?"":bytes,{"Content-Type":item.type,"Content-Length":bytes.length,"Content-Range":"bytes "+start+"-"+end+"/"+item.bytes.length,"Accept-Ranges":"bytes"});
      }
      reply(res,200,req.method==="HEAD"?"":item.bytes,{"Content-Type":item.type,"Content-Length":item.bytes.length});
    }catch{if(!res.headersSent&&!res.destroyed)reply(res,400,"Synthetic demo operation unavailable");}
  });
  server.requestTimeout=10000;server.headersTimeout=5000;
  server.on("error",e=>{console.error("Local demo could not start:",e.code??"error");process.exitCode=1;});
  server.listen(PORT,"127.0.0.1",()=>console.log("Autoreels — synthetic UX demo: "+ORIGIN));
}
main().catch(()=>{console.error("Synthetic UX demo startup failed.");process.exitCode=1;});
