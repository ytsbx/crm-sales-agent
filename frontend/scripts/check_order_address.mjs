import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import ts from 'typescript'
const require = createRequire(import.meta.url)
require.extensions['.ts'] = (module, filename) => module._compile(ts.transpileModule(readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,esModuleInterop:true}}).outputText,filename)
const {pastedOrderAddress: parse} = require('../src/modules/quote/customerOrderAddress.ts')
const base = {province:'湖南省',city:'衡阳市',district:'',address:''}
for (const input of ['湖南省衡阳','湖南衡阳','衡阳','衡阳市','湖南省 衡阳市']) {
  assert.deepEqual({...base,district:'旧区',address:'旧街道',...parse(input)},base)
}
assert.deepEqual(parse('湖南省'),{...base,city:''})
assert.deepEqual(parse('湖南省衡阳市祁东县'),{...base,district:'祁东县'})
assert.deepEqual(parse('湖南衡阳祁东县测试路5号'),{...base,district:'祁东县',address:'测试路5号'})
assert.deepEqual(parse('张三 13800000000 湖南省衡阳市祁东县测试路5号'),{...base,district:'祁东县',address:'测试路5号',receiver_name:'张三',receiver_phone:'13800000000'})
assert.deepEqual(parse('北京市朝阳区'),{province:'北京市',city:'北京市',district:'朝阳区',address:''})
assert.equal(parse('湖南省衡'),null)
assert.equal(parse('湖南省衡阳县'),null)
assert.equal(parse('无效内容'),null)
