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

/** The globals that stay. */
const KEEP = `Object Function Array Number String Boolean Symbol BigInt Math JSON Date RegExp Map Set WeakMap WeakSet
WeakRef Promise Proxy Reflect Error TypeError RangeError SyntaxError EvalError ReferenceError URIError AggregateError
Intl ArrayBuffer DataView Uint8Array Uint8ClampedArray Uint16Array Uint32Array Int8Array Int16Array Int32Array
Float32Array Float64Array NaN Infinity undefined globalThis self parseInt parseFloat isNaN isFinite setTimeout
clearTimeout setInterval clearInterval queueMicrotask addEventListener removeEventListener structuredClone
performance console TextEncoder TextDecoder encodeURIComponent decodeURIComponent encodeURI decodeURI constructor`.split(/\s+/)

/** Longest message, in characters. 5,000 parts take about half of it. */
const MOST = 1_000_000

/** Asks whether the policy is there. `checks/walls.mjs` leaves this out, to see what gets out without a policy. */
const ASK_POLICY = `try { (function () {}).constructor(''); left[left.length] = 'code from text' } catch (refused) {}`

export const PRELUDE = `(function (scope) {
  var Obj = ({}).constructor
  var post = scope.postMessage
  var stringify = (scope.JSON || 0).stringify
  var keep = { __proto__: null, ${KEEP.map((name) => `${name}: 1`).join(', ')} }
  var left = []

  // The global object, and every prototype it has something from.
  for (var at = scope; at && at !== Obj.prototype; at = Obj.getPrototypeOf(at)) {
    var names = Obj.getOwnPropertyNames(at)
    for (var i = 0; i < names.length; i++) {
      var name = names[i]
      if (keep[name]) continue
      try { delete at[name] } catch (refused) {}
      if (!Obj.getOwnPropertyDescriptor(at, name)) continue
      // It can't be deleted, so it is emptied.
      try { Obj.defineProperty(at, name, { value: void 0, writable: false, configurable: false }) } catch (refused) {}
      if (typeof at[name] == 'function' || typeof at[name] == 'object' && at[name]) left[left.length] = name
    }
  }
  ${ASK_POLICY}
  if (left.length) throw 'This browser kept ' + left.join(', ')

  // Counts while the text is made: once it is there, the memory for it is used up already.
  function say(message) {
    var size = 0, sent
    try {
      sent = stringify(message, function (key, value) {
        size += key.length + (typeof value == 'string' ? value.length : 1)
        if (size > ${MOST}) throw 0
        return value
      })
    } catch (error) {
      if (size <= ${MOST}) throw error
    }
    // Written out, one character can take six.
    if (size > ${MOST} || sent && sent.length > ${MOST}) sent = '{"failed":"The widget draws too much"}'
    if (typeof sent == 'string') post(sent)
  }
  Obj.defineProperty(scope, 'postMessage', { value: say })

  // It hears before the script does, which never learns what was asked.
  scope.addEventListener('message', function (event) {
    if (!event.data || !event.data.ping) return
    event.stopImmediatePropagation()
    say({ pong: event.data.ping })
  })
})(this);
`
