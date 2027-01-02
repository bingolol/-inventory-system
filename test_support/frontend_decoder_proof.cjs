/* Narrow proof of the existing decoders' actual input/output semantics.
 * These fingerprints pin reviewed ASTs, not API names or caller sites.
 * An implementation change fails closed until its semantics are re-proven.
 * Required keys come from the actual decoder AST; nothing here can suppress
 * an unresolved downstream read of the returned raw objects. */
const path = require('node:path')
const {createHash} = require('node:crypto')
const omit = new Set(['start','end','loc','extra','comments','leadingComments','innerComments','trailingComments'])
function canonical(n) {
  if (Array.isArray(n)) return n.map(canonical)
  if (n && typeof n === 'object')
    return Object.fromEntries(Object.keys(n).filter(k=>!omit.has(k)).sort().map(k=>[k,canonical(n[k])]))
  return n
}
const fingerprint = n => createHash('sha256').update(JSON.stringify(canonical(n))).digest('hex')
// Pin the whole module scope too: an injected shadow of Object, Array, Map,
// or a changed imported decoder is not the reviewed implementation.
const RESOURCE='49922e4be2859836d9730075dc205047321bb23a8ad8baa12e6c65657ed355dc'
const ALL_PAGES='304e3212723924942bf508433b7581aa5af28ba339a77620282d18603a35a5ca'

function buildDecoderProof(parser, types, walk, sources) {
  const known = new Map(sources.map(entry=>[path.resolve(entry.path),entry.source]))
  const programs = new Map()
  function load(file, hash) {
    if(!known.has(file))return null
    const source=known.get(file)
    try {
      if(!programs.has(file))programs.set(file,parser.parse(source,{sourceType:'module'}).program)
      const program=programs.get(file)
      return fingerprint(program)===hash ? program:null
    } catch {return null}
  }
  function relative(from, spec) {
    if(!spec.startsWith('.'))return null
    const base=path.resolve(path.dirname(from),spec)
    return known.has(base)?base:known.has(base+'.js')?base+'.js':null
  }
  function exportedFunction(program, name) {
    return program?.body.map(n=>types.isExportNamedDeclaration(n)?n.declaration:null)
      .find(n=>types.isFunctionDeclaration(n)&&n.id.name===name)||null
  }
  function pageKeys(program) {
    const decoder=exportedFunction(program,'decodePage')
    if(!decoder || !types.isAssignmentPattern(decoder.params[1]) ||
       !types.isObjectPattern(decoder.params[1].left))return null
    const defaults=Object.fromEntries(decoder.params[1].left.properties
      .filter(p=>types.isObjectProperty(p)&&types.isIdentifier(p.key)&&types.isAssignmentPattern(p.value)
                 &&types.isStringLiteral(p.value.right))
      .map(p=>[p.key.name,p.value.right.value]))
    return typeof defaults.itemsKey==='string'&&typeof defaults.totalKey==='string'?{
      items:defaults.itemsKey,total:defaults.totalKey}:null
  }
  function allPages(from, spec) {
    const file=relative(from,spec), program=file&&load(file,ALL_PAGES)
    if(!program)return null
    const source=program.body.find(n=>types.isImportDeclaration(n)&&
      n.specifiers.some(s=>types.isImportSpecifier(s)&&s.imported.name==='decodePage'&&s.local.name==='decodePage'))
    const resource=source&&relative(file,source.source.value)
    const decoder=resource&&load(resource,RESOURCE)
    const keys=decoder&&pageKeys(decoder)
    const helper=exportedFunction(program,'readAllPages')
    if(!helper||!keys)return null
    // The exact reviewed helper iterates each decoded page's items, reads the
    // concrete row identity and returns those same rows, not transformed values.
    let row=null
    walk(helper,{enter(n){
      if(types.isForOfStatement(n)&&types.isIdentifier(n.right,{name:'items'})
         &&types.isVariableDeclaration(n.left)&&n.left.declarations.length===1&&
         types.isIdentifier(n.left.declarations[0].id)) row=n.left.declarations[0].id.name
    }})
    if(!row)return null
    const rowFields=new Set()
    walk(helper,{enter(n){
      if(types.isMemberExpression(n)&&types.isIdentifier(n.object,{name:row})){
        if(!n.computed&&types.isIdentifier(n.property))rowFields.add(n.property.name)
        else if(types.isStringLiteral(n.property))rowFields.add(n.property.value)
      }
    }})
    return rowFields.size?{...keys,rowFields:[...rowFields]}:null
  }
  return {allPages}
}
module.exports={buildDecoderProof}
