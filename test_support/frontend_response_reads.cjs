/* Test-only response read attribution. Vue SFC/Babel handle all JavaScript syntax.
 * Only local, statically proven response bindings and one member level are followed.
 * No JavaScript from the project's source is executed. */
const fs = require('node:fs')
const path = require('node:path')
const {createRequire} = require('node:module')
const frontendRequire = createRequire(path.join(__dirname, '../frontend/package.json'))
let parser, vue, types, walk
try {
  parser = frontendRequire('@babel/parser')
  vue = frontendRequire('@vue/compiler-sfc')
  types = frontendRequire('@babel/types')
  walk = frontendRequire('estree-walker').walk
} catch (error) {
  console.error('前端响应读键门禁需要当前项目锁定的 Vue/Babel/estree-walker；请按项目规范在 frontend 执行 npm ci。', error.message)
  process.exit(2)
}

const input = JSON.parse(fs.readFileSync(0, 'utf8'))
const language = new Set(input.languageKeys)
const sourceEntries = input.sources.map(entry=>({...entry,
  source:entry.source===undefined?fs.readFileSync(entry.path,'utf8'):entry.source
}))
const {buildDecoderProof} = require('./frontend_decoder_proof.cjs')
const decoderProof = buildDecoderProof(parser,types,walk,sourceEntries)
const member = n => types.isMemberExpression(n) || types.isOptionalMemberExpression(n)
const call = n => types.isCallExpression(n) || types.isOptionalCallExpression(n)
const field = n => member(n) && (!n.computed && types.isIdentifier(n.property) ? n.property.name :
  types.isStringLiteral(n.property) ? n.property.value : null)
const arrayIndex = n => member(n) && n.computed && types.isNumericLiteral(n.property)
const functionNode = n => types.isFunction(n)
const callbacks = new Set(['map','some','every','filter','find','forEach'])

function analyze(program, lineOffset, file) {
  const parents = new WeakMap(), scopes = new WeakMap(), created = new WeakMap()
  const boundIds = new WeakMap(), refs = new Map(), writes = new Set(), calls = []
  let scope = null
  const scopeNode = n => functionNode(n) || [
    'Program','BlockStatement','CatchClause','ForStatement','ForInStatement','ForOfStatement','SwitchStatement','ClassBody'
  ].includes(n.type)
  const nearestFunction = s => functionNode(s.node) || s.node.type === 'Program' ? s : nearestFunction(s.parent)
  function bind(pattern, at, kind) {
    if (!pattern) return
    for (const id of Object.values(types.getBindingIdentifiers(pattern))) {
      const b = {id,kind,scope:at}
      const prior = at.names.get(id.name) || []
      prior.push(b); at.names.set(id.name,prior); boundIds.set(id,b)
    }
  }
  function resolve(id) {
    if (!types.isIdentifier(id)) return null
    for (let s = scopes.get(id); s; s = s.parent) {
      const seen = s.names.get(id.name)
      if (seen) return seen.length === 1 ? seen[0] : null
    }
    return null
  }
  walk(program,{
    enter(n,p) {
      parents.set(n,p)
      const outer = scope
      if (types.isFunctionDeclaration(n) || types.isClassDeclaration(n)) bind(n.id,outer,'declaration')
      if (scopeNode(n)) {
        scope = {node:n,parent:scope,names:new Map()}
        created.set(n,scope)
        if (types.isFunctionExpression(n)) bind(n.id,scope,'declaration')
        if (functionNode(n)) n.params.forEach(param=>bind(param,scope,'param'))
        if (types.isCatchClause(n)) bind(n.param,scope,'param')
      }
      scopes.set(n,scope)
      if (types.isVariableDeclarator(n)) bind(n.id,p.kind === 'var' ? nearestFunction(scope) : scope,p.kind)
      if (types.isImportDeclaration(n)) n.specifiers.forEach(spec=>bind(spec.local,scope,'import'))
      if (call(n) && n.loc) calls.push(n)
    },
    leave(n) { if (created.has(n)) scope=scope.parent },
  })
  walk(program,{
    enter(n,p) {
      if (types.isIdentifier(n) && p && !boundIds.has(n) && types.isReferenced(n,p,parents.get(p))) {
        const b=resolve(n)
        if (b) {const a=refs.get(b)||[];a.push(n);refs.set(b,a)}
      }
      if (types.isAssignmentExpression(n) || types.isUpdateExpression(n)) {
        for(const id of Object.values(types.getBindingIdentifiers(n.left || n.argument))) {
          const b=resolve(id);if(b)writes.add(b)
        }
      }
    },
  })
  const p=n=>parents.get(n)
  function localPromise(id) {
    for(let s=scopes.get(id);s;s=s.parent)if(s.names.has('Promise'))return true
    return false
  }
  let promiseEscapes=false
  walk(program,{enter(n,parent){
    if(member(n)&&field(n)==='Promise'&&types.isIdentifier(n.object)
       &&['globalThis','window','self','global'].includes(n.object.name))promiseEscapes=true
    if(!types.isIdentifier(n,{name:'Promise'})||boundIds.has(n)||localPromise(n))return
    if(types.isAssignmentExpression(parent)&&parent.left===n||types.isUpdateExpression(parent)&&parent.argument===n) {
      promiseEscapes=true;return
    }
    if(!types.isReferenced(n,parent,p(parent)))return
    const invoked=p(parent)
    if(!types.isMemberExpression(parent)||parent.object!==n||parent.computed||!types.isCallExpression(invoked)
       ||invoked.callee!==parent||!['all','resolve','reject','allSettled','race','any'].includes(field(parent)))promiseEscapes=true
  }})
  function readFor(original) {
    const keys=new Set(), active=new Set()
    const unknown=(prefix,label)=>keys.add([prefix,label].filter(Boolean).join('.'))
    const add=(prefix,name)=>{
      if (name === null) {unknown(prefix,'<未解析动态响应键>');return null}
      if (name === false) return null
      if (prefix && language.has(name)) return prefix
      const value=[prefix,name].filter(Boolean).join('.')
      if (value.split('.').length > 2) {unknown(prefix,'<未解析深层响应键>');return null}
      keys.add(value);return value
    }
    function consumePattern(pattern,prefix) {
      if (types.isIdentifier(pattern)) {trace(boundIds.get(pattern),prefix);return}
      if (types.isObjectPattern(pattern)) {
        for(const prop of pattern.properties) {
          if (!types.isObjectProperty(prop)) {unknown(prefix,'<未解析响应解构>');continue}
          const key=(!prop.computed&&types.isIdentifier(prop.key))?prop.key.name:
            types.isStringLiteral(prop.key)?prop.key.value:null
          const next=add(prefix,key)
          if(next)consumePattern(prop.value,next)
        }
      } else if (types.isAssignmentPattern(pattern)) consumePattern(pattern.left,prefix)
      else unknown(prefix,'<未解析响应解构>')
    }
    function trace(b,prefix) {
      if (!b || writes.has(b) || active.has(b)) {unknown(prefix,'<未解析响应绑定>');return}
      active.add(b)
      for(const ref of refs.get(b)||[]) consume(ref,prefix)
      active.delete(b)
    }
    function consumeResult(n,prefix) {
      const parent=p(n)
      if (types.isVariableDeclarator(parent)&&parent.init===n) {consumePattern(parent.id,prefix);return}
      if (types.isAssignmentExpression(parent)&&parent.right===n) {
        // Entire response/state member now escapes the local binding.
        unknown(prefix,'<未解析响应跨作用域>')
      } else if (types.isReturnStatement(parent) || (functionNode(parent)&&parent.body===n)) {
        unknown(prefix,'<未解析响应跨作用域>')
      } else if (call(parent) && parent.arguments.includes(n)) {
        // Passing the complete response to an arbitrary helper isn't a proven read.
        const callee=parent.callee
        const isArrayCheck=member(callee)&&types.isIdentifier(callee.object,{name:'Array'})&&field(callee)==='isArray'
        if (!isArrayCheck) unknown(prefix,'<未解析响应传递>')
      } else if (types.isObjectProperty(parent)&&parent.value===n) {
        unknown(prefix,'<未解析响应跨作用域>')
      } else if (types.isSpreadElement(parent)) {
        unknown(prefix,'<未解析响应扩展>')
      } else if (member(parent)&&parent.object===n) {
        consumeMember(parent,prefix)
      }
    }
    function callbackFor(method,ownerPrefix) {
      const invoked=p(method)
      if (!call(invoked)||invoked.callee!==method||!callbacks.has(field(method)))return false
      const cb=invoked.arguments[0]
      if(!functionNode(cb)||!cb.params[0])unknown(ownerPrefix,'<未解析元素读键>')
      else consumePattern(cb.params[0],ownerPrefix)
      const destination=p(invoked)
      if(types.isAssignmentExpression(destination)&&destination.right===invoked&&member(destination.left)&&field(destination.left)==='value')
        unknown(ownerPrefix,'<未解析响应跨作用域>')
      if(types.isVariableDeclarator(destination)&&destination.init===invoked) {
        if(['find','filter'].includes(field(method)))consumePattern(destination.id,ownerPrefix)
        else if(field(method)==='map'&&(!types.isIdentifier(destination.id)
                 ||(refs.get(boundIds.get(destination.id))||[]).length))unknown(ownerPrefix,'<未解析元素变换>')
      }
      return true
    }
    function consumeMember(n,prefix) {
      if (arrayIndex(n)) {
        // Actual numeric indexing addresses an element instead of inventing a new response field.
        consume(n,prefix);return
      }
      const key=field(n)
      if(key===null){unknown(prefix,'<未解析动态响应键>');return}
      if(callbackFor(n,prefix)) {if(!prefix)keys.add(key);return}
      if(prefix&&call(p(n))&&p(n).callee===n&&!language.has(key)) {
        unknown(prefix,'<未解析成员操作>');return
      }
      const next=add(prefix,key)
      if(next===null)return
      const parent=p(n)
      if(member(parent)&&parent.object===n) {
        if (arrayIndex(parent)) consume(parent,next)
        else if (callbackFor(parent,next)) return
        else if (field(parent)!==null&&language.has(field(parent))) return
        else if (call(p(parent))&&p(parent).callee===parent) unknown(next,'<未解析成员操作>')
        else consumeMember(parent,next)
      } else if(types.isVariableDeclarator(parent)&&parent.init===n) {
        consumePattern(parent.id,next)
      } else if(types.isAssignmentExpression(parent)&&parent.right===n&&member(parent.left)&&field(parent.left)==='value'
                && (key==='items'||prefix)) {
        unknown(next,'<未解析响应跨作用域>')
      }
      // The concrete field itself has been checked. Scalar operations/returns need no second read proof.
    }
    function consume(n,prefix) {
      const parent=p(n)
      if (!parent)return
      if(member(parent)&&parent.object===n){consumeMember(parent,prefix);return}
      if(types.isBinaryExpression(parent,{operator:'in'})&&parent.right===n) {
        add(prefix,types.isStringLiteral(parent.left)?parent.left.value:null);return
      }
      consumeResult(n,prefix)
    }
    // Narrow proof only: native Promise.all on a literal, no spread/holes;
    // the exact response promise only catches rejection with a literal null.
    // A conditional may use native Promise.resolve(null) as its other branch.
    // No arbitrary callback, Promise alias, member substitution or transformed
    // promise is considered the original response value.
    function literalCatchAllBinding(n) {
      // Only a lexically bound actual API import, never a local function or
      // a same-named shadow that the legacy endpoint scanner may confuse.
      const callee=n.callee
      const apiIdentity=types.isMemberExpression(callee)&&!callee.computed?callee.object:
        types.isIdentifier(callee)?callee:null
      const imported=apiIdentity&&resolve(apiIdentity)
      if(!imported||imported.kind!=='import'||writes.has(imported))return false
      const spec=p(imported.id), importDeclaration=p(spec)
      if(!types.isImportDeclaration(importDeclaration)||!/(^|\/)api\/[^/]+$/.test(importDeclaration.source.value))return false
      if(types.isMemberExpression(callee)?!(types.isImportDefaultSpecifier(spec)||types.isImportNamespaceSpecifier(spec)):
          !types.isImportSpecifier(spec))return false
      // Refuse imports that escape as values or have methods reassigned in
      // this file, rather than treating their spelling as promise evidence.
      if((refs.get(imported)||[]).some(ref=>{
        const owner=p(ref)
        if(types.isImportSpecifier(spec))return !call(owner)||owner.callee!==ref
        return !types.isMemberExpression(owner)||owner.object!==ref||owner.computed
          ||!call(p(owner))||p(owner).callee!==owner
      }))return false
      const catchMember=p(n), caught=p(catchMember)
      if(!types.isMemberExpression(catchMember)||catchMember.object!==n||catchMember.computed||field(catchMember)!=='catch'
        ||!types.isCallExpression(caught)||caught.callee!==catchMember||caught.arguments.length!==1)return false
      const fallback=caught.arguments[0]
      if(!types.isArrowFunctionExpression(fallback)||fallback.async||fallback.params.length||!types.isNullLiteral(fallback.body))return false
      const nativePromiseCall=(invoked,method)=>{
        if(!types.isCallExpression(invoked)||!types.isMemberExpression(invoked.callee)||invoked.callee.computed
          ||field(invoked.callee)!==method||!types.isIdentifier(invoked.callee.object,{name:'Promise'}))return false
        return !promiseEscapes&&!localPromise(invoked.callee.object)
      }
      n=caught
      const branch=p(n)
      if(types.isConditionalExpression(branch)&&(branch.consequent===n||branch.alternate===n)) {
        const other=branch.consequent===n?branch.alternate:branch.consequent
        if(!nativePromiseCall(other,'resolve')||other.arguments.length!==1||!types.isNullLiteral(other.arguments[0]))return false
        n=branch
      }
      const values=p(n), all=p(values)
      if(!types.isArrayExpression(values)||values.elements.some(e=>!e||types.isSpreadElement(e))
        ||!nativePromiseCall(all,'all')||all.arguments.length!==1||all.arguments[0]!==values)return false
      const awaited=p(all), declaration=p(awaited)
      if(!types.isAwaitExpression(awaited)||awaited.argument!==all||!types.isVariableDeclarator(declaration)
        ||declaration.init!==awaited||!types.isVariableDeclaration(p(declaration),{kind:'const'})
        ||!types.isArrayPattern(declaration.id))return false
      const index=values.elements.indexOf(n)
      const binding=declaration.id.elements[index]
      if(index<0||!types.isIdentifier(binding)||declaration.id.elements.slice(0,index).some(e=>types.isRestElement(e)))return false
      const b=boundIds.get(binding)
      if(!b||writes.has(b))unknown('','<未解析响应绑定>')
      else for(const ref of refs.get(b)||[]) {
        const owner=p(ref)
        if(member(owner)&&owner.object===ref) {
          let outer=owner
          while(member(p(outer))&&p(outer).object===outer)outer=p(outer)
          const use=p(outer)
          if(types.isAssignmentExpression(use)&&use.left===outer||types.isUpdateExpression(use)
             ||types.isUnaryExpression(use,{operator:'delete'}))unknown('','<未解析响应绑定>')
          else consumeMember(owner,'')
        } else if(!((types.isConditionalExpression(owner)||types.isIfStatement(owner))&&owner.test===ref)) {
          // A whole result may not escape into an array, return, helper or
          // unknown alias even when this same binding has provable field reads.
          unknown('','<未解析响应跨作用域>')
        }
      }
      return true
    }
    function readAllPagesBinding(n) {
      const cb=p(n), wrapper=p(cb)
      if(!types.isArrowFunctionExpression(cb)||cb.async||cb.body!==n||
         !types.isIdentifier(cb.params[0])||cb.params.length!==1||
         !types.isCallExpression(wrapper)||wrapper.arguments[0]!==cb||
         !types.isIdentifier(wrapper.callee))return false
      const helper=resolve(wrapper.callee)
      if(!helper||helper.kind!=='import'||writes.has(helper))return false
      const spec=p(helper.id), declaration=p(spec)
      if(!types.isImportSpecifier(spec)||spec.imported.name!=='readAllPages'
         ||!types.isImportDeclaration(declaration))return false
      const proof=decoderProof.allPages(file,declaration.source.value)
      if(!proof)return false
      // The exact callback result must be the unmodified API response from an
      // actual lexical API import, never a local/shadowed function or mutated
      // API object. Keep direct function-reference paths unresolved for the
      // separate caller scanner (no invented API-call location).
      const callee=n.callee
      const api=types.isMemberExpression(callee)&&!callee.computed?callee.object:
        types.isIdentifier(callee)?callee:null
      const imported=api&&resolve(api)
      if(!imported||imported.kind!=='import'||writes.has(imported))return false
      const apiSpec=p(imported.id), apiDecl=p(apiSpec)
      if(!types.isImportDeclaration(apiDecl)||!/(^|\/)api\/[^/]+$/.test(apiDecl.source.value))return false
      if(types.isMemberExpression(callee)?!(types.isImportDefaultSpecifier(apiSpec)||types.isImportNamespaceSpecifier(apiSpec)):
          !types.isImportSpecifier(apiSpec))return false
      if((refs.get(imported)||[]).some(ref=>{
        const owner=p(ref)
        if(types.isImportSpecifier(apiSpec))return !call(owner)||owner.callee!==ref
        return !types.isMemberExpression(owner)||owner.object!==ref||owner.computed||
          !call(p(owner))||p(owner).callee!==owner
      }))return false
      keys.add(proof.items);keys.add(proof.total)
      for(const fieldName of proof.rowFields)add(proof.items,fieldName)
      // Returned values are the actual raw response rows: all remaining reads
      // still need proof, including escape to reactive state and other helpers.
      if(!awaitBinding(wrapper,proof.items,true))unknown(proof.items,'<未解析解码列表传递>')
      return true
    }
    function awaitBinding(n,prefix='',strictPromise=false) {
      let index=null
      /***** Promise.all preserves positional association; conditionals preserve BOTH possible sources. *****/
      if(types.isArrayExpression(p(n))&&call(p(p(n)))) {
        const array=p(n), promise=p(array), callee=promise.callee
        if(member(callee)&&types.isIdentifier(callee.object,{name:'Promise'})&&field(callee)==='all') {
          if(strictPromise&&(promiseEscapes||localPromise(callee.object)||callee.computed||
             !types.isCallExpression(promise)||promise.arguments.length!==1||
             array.elements.some(e=>!e||types.isSpreadElement(e))))return false
          index=array.elements.indexOf(n);n=promise
        }
      }
      let awaited=false
      for(let parent=p(n);parent;parent=p(n)) {
        if(types.isAwaitExpression(parent)&&parent.argument===n){awaited=true;n=parent;continue}
        if(types.isConditionalExpression(parent)&&(parent.consequent===n||parent.alternate===n)){n=parent;continue}
        if(types.isParenthesizedExpression(parent)&&parent.expression===n){n=parent;continue}
        break
      }
      if(!awaited)return false
      const parent=p(n)
      if(types.isVariableDeclarator(parent)&&parent.init===n) {
        if(index!==null) {
          if(types.isArrayPattern(parent.id)&&parent.id.elements[index])consumePattern(parent.id.elements[index],prefix)
          else unknown(prefix,'<未解析Promise.all结果绑定>')
        } else consumePattern(parent.id,prefix)
      } else if(types.isAssignmentExpression(parent)&&parent.right===n) unknown(prefix,'<未解析响应赋值>')
      else if(types.isReturnStatement(parent)||call(parent))unknown(prefix,'<未解析响应传递>')
      else if(strictPromise)unknown(prefix,'<未解析解码列表传递>')
      return true
    }
    if(!readAllPagesBinding(original)&&!literalCatchAllBinding(original)&&!awaitBinding(original)) {
      const m=p(original), inv=member(m)&&p(m)
      if(member(m)&&field(m)==='then'&&call(inv)&&inv.callee===m&&functionNode(inv.arguments[0])) {
        const cb=inv.arguments[0];if(cb.params[0])consumePattern(cb.params[0],'')
      }
    }
    return [...keys].sort()
  }
  // Binary consumers are not JSON-read omissions. Prove exact scoped loader
  // and actual API transport from the same lexical AST, in separate metadata.
  function boundImport(id) {
    const b=resolve(id), spec=b&&p(b.id), declaration=spec&&p(spec)
    if(!b||b.kind!=='import'||writes.has(b)||!types.isImportDeclaration(declaration))return null
    return {spec,source:declaration.source.value}
  }
  function memberPath(n) {
    if(types.isIdentifier(n))return n.name
    if(!types.isMemberExpression(n)||n.computed||!field(n))return null
    const owner=memberPath(n.object)
    return owner?owner+'.'+field(n):null
  }
  function binaryPreview(n) {
    const apiMember=n.callee, apiImport=member(apiMember)&&boundImport(apiMember.object)
    if(!apiImport||!types.isImportDefaultSpecifier(apiImport.spec)||!/^\.\.\/api\/[^/]+$/.test(apiImport.source)
       ||apiMember.computed||n.arguments.length!==2)return null
    const cb=p(n), loading=p(cb)
    if(!types.isArrowFunctionExpression(cb)||cb.body!==n||cb.params.length!==1||!types.isIdentifier(cb.params[0])
       ||resolve(n.arguments[1])!==boundIds.get(cb.params[0])||!types.isCallExpression(loading)||loading.arguments.length!==3
       ||loading.arguments[0]!==cb||!types.isMemberExpression(loading.callee)||loading.callee.computed||field(loading.callee)!=='load'
       ||!types.isIdentifier(loading.arguments[2]))return null
    const owner=resolve(loading.callee.object), init=owner&&p(owner.id).init
    const helper=types.isCallExpression(init)&&boundImport(init.callee)
    if(!owner||owner.kind!=='const'||writes.has(owner)||!helper||helper.source!=='../composables/useLedgerBoundBlob'
       ||!types.isImportSpecifier(helper.spec)||helper.spec.imported.name!=='useLedgerBoundBlob'||init.arguments.length!==1)return null
    if((refs.get(owner)||[]).some(ref=>{
      const access=p(ref), use=p(access)
      return !member(access)||access.object!==ref||
        (field(access)==='load'&&(!call(use)||use.callee!==access))||
        (types.isAssignmentExpression(use)&&use.left===access)||types.isUpdateExpression(use)||types.isUnaryExpression(use,{operator:'delete'})
    }))return null
    const allowed=loading.arguments[1]
    if(!types.isArrayExpression(allowed)||allowed.elements.length!==1)return null
    let mime=allowed.elements[0], mimeSource
    if(types.isStringLiteral(mime))mimeSource='literal:'+mime.value
    else {
      if(types.isIdentifier(mime)) {
        const b=resolve(mime)
        if(!b||b.kind!=='const'||writes.has(b))return null
        mime=p(b.id).init
      }
      mimeSource=memberPath(mime)
      if(!mimeSource||!mimeSource.endsWith('.mime_type'))return null
    }
    return [apiImport.source.split('/').at(-1),field(apiMember),mimeSource]
  }
  function binaryApiExport(n) {
    const api=n.callee, imported=member(api)&&boundImport(api.object)
    if(!imported||imported.source!=='./index'||!types.isImportDefaultSpecifier(imported.spec)
       ||api.computed||field(api)!=='get'||n.arguments.length!==2||!types.isObjectExpression(n.arguments[1]))return null
    const last=n.arguments[1].properties.at(-1)
    if(!types.isObjectProperty(last)||last.computed||!types.isIdentifier(last.key,{name:'responseType'})
       ||!types.isStringLiteral(last.value,{value:'blob'}))return null
    const arrow=p(n), decl=p(arrow)
    if(!types.isArrowFunctionExpression(arrow)||arrow.body!==n||!types.isVariableDeclarator(decl)||decl.init!==arrow
       ||!types.isIdentifier(decl.id)||!types.isVariableDeclaration(p(decl),{kind:'const'})
       ||!types.isExportNamedDeclaration(p(p(decl))))return null
    return decl.id.name
  }
  const events={}, previews={}, exports={}
  for(const n of calls) {
    const name=types.isIdentifier(n.callee)?n.callee.name:field(n.callee)
    if(!name)continue
    const line=n.loc.start.line+lineOffset
    // Multi-line member expressions: use the actual callee property line, matching the caller scanner.
    const actualLine=member(n.callee)?n.callee.property.loc.start.line+lineOffset:line
    const index=`${actualLine}:${name}`
    const result=readFor(n)
    if(!events[index])events[index]=[]
    events[index].push(result)
    const preview=binaryPreview(n), exported=binaryApiExport(n)
    if(preview)(previews[index]??=[]).push(preview)
    if(exported)(exports[exported]??=[]).push('GET')
  }
  const output={}
  for(const [index,seen] of Object.entries(events)) {
    const values=new Set(seen.flat())
    if(seen.length>1&&values.size)values.add('<未解析同一行多调用>')
    if(values.size)output[index]=[...values].sort()
  }
  for(const [index,proofs] of Object.entries(previews))if(events[index].length===1&&proofs.length===1)
    output['@binary-consumer:'+index]=proofs[0]
  for(const [name,modes] of Object.entries(exports))if(modes.length===1)output['@binary-api:'+name]=modes
  return output
}
function parseSource(source,file) {
  const result={}
  const blocks=[]
  if(file.endsWith('.vue')) {
    const parsed=vue.parse(source,{filename:file,sourceMap:false})
    if(parsed.errors.length)throw new Error(`${file}: ${parsed.errors.map(String).join('; ')}`)
    for(const block of [parsed.descriptor.script,parsed.descriptor.scriptSetup]) {
      if(block)blocks.push({code:block.content,offset:block.loc.start.line-1,lang:block.lang||'js'})
    }
  } else blocks.push({code:source,offset:0,lang:file.endsWith('.ts')?'ts':'js'})
  for(const block of blocks) {
    const plugins=block.lang==='ts'?['typescript']:block.lang==='tsx'?['typescript','jsx']:block.lang==='jsx'?['jsx']:[]
    const ast=parser.parse(block.code,{sourceType:'unambiguous',plugins})
    Object.assign(result,analyze(ast.program,block.offset,file))
  }
  return result
}
try{
  const out={}
  for(const entry of sourceEntries) {
    out[entry.path]=parseSource(entry.source,entry.path)
  }
  process.stdout.write(JSON.stringify(out))
}catch(error){
  console.error('前端响应读键AST解析无法核实:',error.stack||error.message)
  process.exit(2)
}
