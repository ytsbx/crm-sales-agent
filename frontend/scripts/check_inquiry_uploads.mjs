import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import ts from 'typescript'
import {create} from 'zustand'
const source=readFileSync(new URL('../src/shared/components/UploadProgress.tsx',import.meta.url),'utf8')
const code=ts.transpileModule(source.replace('const useTasks =','export const useTasks ='),{compilerOptions:{
  module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX
}}).outputText
let reset,active=0,peak=0,uploads=0,links=0,epoch=0
const deps={create, useAuthStore:{subscribe:fn=>{reset=fn}}, currentAuthEpoch:()=>epoch,
  Toast:{success(){},error(){}},queryClient:{invalidateQueries(){}},
  api:{post:async()=>{const id=++uploads;peak=Math.max(peak,++active)
    await new Promise(resolve=>setTimeout(resolve,5));active--;return {id}}}}
const methods={}
new Function('require','exports','window',code)(()=>deps,methods,{addEventListener(){},removeEventListener(){}})
const run=()=>methods.uploadInBackground(new File(['image'],'test.png'),'/mock',new FormData(),['files'],'图片',undefined,{
  after:async(id)=>{links++;if(id===2 && links===2) throw Error('模拟关联失败')}
})
const wait=()=>new Promise(resolve=>setTimeout(resolve,60))
const tasks=()=>methods.useTasks.getState().tasks
run();run();run();await wait()
assert.equal(peak,2);assert.equal(tasks().length,1)
const retry=tasks()[0].retry
retry();retry();await wait()
assert.equal(uploads,3);assert.equal(links,4);assert.equal(tasks().length,0)
run();run();run();epoch++;reset({token:'new'},{token:'old'});await wait()
assert.equal(tasks().length,0);assert.equal(links,4)
console.log('Upload queue passed')
