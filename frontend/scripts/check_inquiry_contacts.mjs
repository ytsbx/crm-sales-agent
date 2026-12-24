import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import ts from 'typescript'
const source = readFileSync(new URL('../src/modules/knowledge/inquiry-contacts.ts', import.meta.url), 'utf8')
const js = ts.transpileModule(source, {compilerOptions:{module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2022}}).outputText
const { inquiryContacts, oaContact, contactChoice } = await import('data:text/javascript,' + encodeURIComponent(js))
const company = '云杉、贸易'
const rows = [{name:'张三', mobile:'13800000000'}, {name:'李四', mobile:''}, {name:'王五', mobile:'0571-88886666'}]
const text = '云杉、贸易、张三、13800000000、李四、王五、0571-88886666'
assert.equal(oaContact(company, rows), text)
assert.deepEqual(inquiryContacts(company, {}, rows), rows)
assert.deepEqual(inquiryContacts(company, {customer_contact:text}, []), rows)
assert.deepEqual(inquiryContacts(company, {contact_rows:JSON.stringify(rows)}, []), rows)
assert.deepEqual(inquiryContacts(company, {customer_contact:company+'、13900000000'}, []), [{name:'',mobile:'13900000000'}])
assert.equal(oaContact(company, inquiryContacts(company, {}, [])), company)
assert.equal(oaContact(company, inquiryContacts(company, {customer_contact:'李四 0571-00000000'}, [])),company+'、李四 0571-00000000')
console.log('Inquiry contacts passed')
assert.equal(contactChoice(rows[0], []), '')
assert.ok(contactChoice(rows[1], []))
assert.ok(contactChoice({...rows[0],mobile:'+86 138-0000-0000'}, rows))
assert.ok(contactChoice({...rows[0],mobile:'138****0000'}, []))
assert.equal(contactChoice(rows[2], []), '')
