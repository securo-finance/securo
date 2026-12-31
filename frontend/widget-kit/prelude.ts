/**
 * The first lines of every widget's worker: take away every global outside a
 * short list, then answer Securo's "still there?" messages.
 *
 * A function the plugin declares at the top level exists before these lines
 * run, under any name it likes (`function Set(){}`). So they use no global by
 * name, only `this`, literals and what hangs off them, and when something is
 * wrong they throw before they call anything that could be the plugin's. A
 * plain number that can't be deleted may stay (Chromium's TEMPORARY); anything
 * that could do something stops the widget.
 *
 * `import()` is syntax and can't be taken away: only the frame's policy stops
 * it. The policy also refuses code made from text, so where that still works
 * the policy isn't there, and the widget doesn't start.
 *
 * What a script sends goes out as text of a bounded length. As objects, a few
 * bytes could stand for a list of millions, and the frame would choke on it.
 */
/** Longest message, in characters, counted while it is made. 5,000 parts take about half of it. */
const MOST = 1_000_000
const KEEP = `Object Function Array Number String Boolean Symbol BigInt Math JSON Date RegExp Map Set WeakMap WeakSet
WeakRef Promise Proxy Reflect Error TypeError RangeError SyntaxError EvalError ReferenceError URIError AggregateError
Intl ArrayBuffer DataView Uint8Array Uint8ClampedArray Uint16Array Uint32Array Int8Array Int16Array Int32Array
Float32Array Float64Array NaN Infinity undefined globalThis self parseInt parseFloat isNaN isFinite setTimeout
clearTimeout setInterval clearInterval queueMicrotask addEventListener removeEventListener structuredClone
performance console TextEncoder TextDecoder encodeURIComponent decodeURIComponent encodeURI decodeURI constructor`.split(/\s+/)

export const PRELUDE = `(function(g){var O=({}).constructor,post=g.postMessage,text=(g.JSON||0).stringify,keep={__proto__:null,${KEEP.map((k) => k + ':1').join(',')}},left=[],o=g,ks,i,k;
while(o&&o!==O.prototype){ks=O.getOwnPropertyNames(o);for(i=0;i<ks.length;i++){k=ks[i];if(keep[k])continue;try{delete o[k]}catch(e){}if(O.getOwnPropertyDescriptor(o,k)){try{O.defineProperty(o,k,{value:void 0,writable:false,configurable:false})}catch(e){}if(typeof o[k]=='function'||typeof o[k]=='object'&&o[k])left[left.length]=k}}o=O.getPrototypeOf(o)}
try{(function(){}).constructor('');left[left.length]='code from text'}catch(e){}
if(left.length)throw 'This browser kept '+left.join(', ');
function say(m){var n=0,t;try{t=text(m,function(k,v){n+=k.length+(typeof v=='string'?v.length:1);if(n>${MOST})throw 0;return v})}catch(e){if(n<=${MOST})throw e;t='{"failed":"The widget draws too much"}'}if(typeof t=='string')post(t)}
O.defineProperty(g,'postMessage',{value:say});
g.addEventListener('message',function(e){if(e.data&&e.data.ping){e.stopImmediatePropagation();say({pong:e.data.ping})}})})(this);
`
