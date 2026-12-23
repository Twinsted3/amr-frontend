// Optional read-only verification of a local CAD extraction against the original model space.
// Arguments: installed libredwg-web directory, source DWG, source.json, new report path.
import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
const [library,input,reference,output] = process.argv.slice(2);
const {Dwg_File_Type,LibreDwg}=await import(pathToFileURL(path.resolve(library,'dist/libredwg-web.js')));
const lib=await LibreDwg.create(path.resolve(library,'wasm').replaceAll('\\','/')+'/');
const file=fs.readFileSync(input);
const database=lib.convert(lib.dwg_read_data(file.buffer.slice(file.byteOffset,file.byteOffset+file.byteLength),Dwg_File_Type.DWG));
const blocks=new Map(database.tables.BLOCK_RECORD.entries.map(b=>[b.name,b]));
const model=blocks.get('*Model_Space');
const {agv}=JSON.parse(fs.readFileSync(reference,'utf8'));
const extracted=[],types={},nearby=[],otherRoutes=[];
for (const item of model.entities){
  if (item.isVisible===false)continue;
  if(item.layer==='AGV线路'){
    types[item.type]=(types[item.type]||0)+1;
    if(item.type==='LWPOLYLINE'||item.type==='SPLINE'){
      const vs=item.vertices||item.controlPoints;
      extracted.push([item.colorIndex,...vs.flatMap(pt=>[pt.x,pt.y])]);
    } else otherRoutes.push([item.type,item.colorIndex,item.name]);
  }
}
const regions={
  isolated:[71800,178600,76800,184000],red:[33000,183000,43200,189500],
  store:[116500,173500,124000,180000],adjacent:[47000,185100,85000,190000],
};
const stats=Object.fromEntries(Object.keys(regions).map(k=>[k,{lines:0,insertions:0,blocks:{}}]));
const xy=(m,p)=>[m[0]*p.x+m[2]*p.y+m[4],m[1]*p.x+m[3]*p.y+m[5]];
let ignored=0,hiddenRoutes=0;
function walk(name,m,depth){
  const block=blocks.get(name);
  if(!block||depth>18){ignored++;return;}
  for(const e of block.entities){
    if(e.isVisible===false)continue;
    if(depth>0&&e.layer==='AGV线路')hiddenRoutes++;
    if(e.type==='INSERT'){
      const p=xy(m,e.insertionPoint),a=e.rotation||0,c=Math.cos(a),s=Math.sin(a);
      const col=(e.xScale||1),row=(e.yScale||1),origin=blocks.get(e.name)?.basePoint||{x:0,y:0};
      const u=(m[0]*c+m[2]*s)*col,v=(m[1]*c+m[3]*s)*col,w=(m[2]*c-m[0]*s)*row,h=(m[3]*c-m[1]*s)*row;
      for(const [k,[l,b,r,t]] of Object.entries(regions)){
        if(p[0]<l||p[0]>r||p[1]<b||p[1]>t)continue;
        stats[k].insertions++;
        if(depth===0)nearby.push([k,e.name,e.layer,...p.map(x=>Math.round(x))]);
      }
      walk(e.name,[u,v,w,h,p[0]-u*origin.x-w*origin.y,p[1]-v*origin.x-h*origin.y],depth+1);
    } else if(e.type==='LINE'||e.type==='LWPOLYLINE'){
      const pts=(e.type==='LINE'?[e.startPoint,e.endPoint]:e.vertices).map(p=>xy(m,p));
      for(let i=1;i<pts.length;i++){
        const [x,y]=pts[i-1],[X,Y]=pts[i];
        for(const [k,[l,b,r,t]] of Object.entries(regions)){
          if(Math.max(x,X)<l||Math.min(x,X)>r||Math.max(y,Y)<b||Math.min(y,Y)>t)continue;
          stats[k].lines++;
          stats[k].blocks[name]=(stats[k].blocks[name]||0)+1;
        }
      }
    }
  }
}
walk('*Model_Space',[1,0,0,1,0,0],0);
for(const r of Object.values(stats))r.blocks=Object.entries(r.blocks).sort((a,b)=>b[1]-a[1]).slice(0,12);
const delta=agv.map((row,i)=>row.length===extracted[i]?.length ?
  Math.max(...row.map((v,j)=>Math.abs(v-extracted[i][j]))) : -1);
const ok=extracted.length===38&&delta.every(x=>x>=0&&x<.001);
const report={model:model.entities.length,types,otherRoutes,hiddenRoutes,regions,stats,nearby,ignored,
  count:extracted.length,delta,ok,limits:'同一解析器读取模型空间原线。图块统计用于定位核对，图形包围框不等于实测通行净空。'};
fs.writeFileSync(output,JSON.stringify(report,null,2),{flag:'wx'});
console.log(JSON.stringify({types,count:extracted.length,ignored,hiddenRoutes,ok}));
if(!ok)process.exitCode=1;
