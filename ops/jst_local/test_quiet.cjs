'use strict'
const test=require('node:test'), assert=require('node:assert/strict'),fs=require('node:fs')
const {Quiet,settings,PROFILE}=require('./quiet.cjs')
test('scheduled collector never invokes a visible fallback',async()=>{
  const src=fs.readFileSync(require.resolve('./browser.cjs'),'utf8').split('async function main(')[1]
  assert.match(src,/new Quiet/)
  assert.doesNotMatch(src,/new Edge|signin|sessionFile/)
  assert.doesNotMatch(fs.readFileSync(require.resolve('./quiet.cjs'),'utf8'),/headless:false|\.local\/bin|signin/)
  assert.equal(settings().headless,true)
  assert.equal(settings().chromiumSandbox,true)
  assert.match(PROFILE,/\/quiet-profile$/)
  const quiet=new Quiet({})
  await assert.rejects(quiet.goto('https://unrelated.invalid/'),/INVALID_REQUEST/)
  await quiet.stop()
})
test('two independent requests must enter the browser one at a time',async()=>{
  const {reserve}=require('./quiet.cjs')
  const dir=fs.mkdtempSync(require('node:path').join(require('node:os').tmpdir(),'crm-slot-'))
  try{
    const release=await reserve(dir)
    let entered=false
    const second=reserve(dir).then(done=>{entered=true;done()})
    await new Promise(resolve=>setTimeout(resolve,300))
    release()
    assert.equal(entered,false)
    await second
    assert.equal(entered,true)
  }finally{fs.rmSync(dir,{recursive:true,force:true})}
})
