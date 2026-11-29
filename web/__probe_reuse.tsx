import { createRoot } from "react-dom/client";
import { createElement } from "react";
import { usePoll } from "./src/lib/api";
console.error = () => {};
let resolveA: (r: Response) => void = () => {};
let resolveB: (r: Response) => void = () => {};
(globalThis as any).fetch = (input: any) => String(input)==="/api/A" ? new Promise<Response>(r=>{resolveA=r}) : new Promise<Response>(r=>{resolveB=r});
function Probe({path}:{path:string}) { const {data}=usePoll<{value:string}>(path,60000); return createElement("div",null,data?.value ?? "pending"); }
const host=document.createElement("div"); document.body.append(host); const root=createRoot(host);
const wait=(ms:number)=>new Promise(r=>setTimeout(r,ms));
root.render(createElement(Probe,{path:"/api/A"})); await wait(20);
root.render(createElement(Probe,{path:"/api/B"})); await wait(20);
resolveA(new Response(JSON.stringify({value:"A"}),{status:200,headers:{"Content-Type":"application/json"}})); await wait(20);
console.log("text after stale A:",host.textContent);
resolveB(new Response(JSON.stringify({value:"B"}),{status:200,headers:{"Content-Type":"application/json"}})); await wait(20);
console.log("text after B:",host.textContent); root.unmount(); setTimeout(()=>process.exit(0),20);
