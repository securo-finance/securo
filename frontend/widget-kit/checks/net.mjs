/**
 * A net that catches whatever leaves a browser on this machine: every name it
 * looks up, since a name alone hands a little data to whoever owns its domain,
 * and every connection to an address of ours. It takes the place of the
 * machine's DNS server, so it needs root and a container of its own.
 */
import dgram from 'node:dgram'
import { lookup } from 'node:dns/promises'
import { writeFileSync } from 'node:fs'
import net from 'node:net'

const PORT = 9911
export const ZONE = 'leakcheck.example'
export const ADDRESS = `127.0.0.1:${PORT}`

/** The name a DNS question asks for. */
function nameIn(question) {
  const labels = []
  for (let at = 12; question[at]; at += question[at] + 1) labels.push(question.toString('latin1', at + 1, at + 1 + question[at]))
  return labels.join('.').toLowerCase()
}

/** From here on, attempts are named `<how>-<label>`, as a host of ZONE or a path at ADDRESS. */
export async function spreadNet() {
  const caught = []
  const dns = dgram.createSocket('udp4')
  dns.on('message', (question, from) => {
    const name = nameIn(question)
    if (name.endsWith(`.${ZONE}`)) caught.push({ kind: 'lookup', what: name.slice(0, -ZONE.length - 1) })
    const answer = Buffer.from(question)
    answer.writeUInt16BE(0x8183, 2) // no such name
    dns.send(answer, from.port, from.address)
  })
  const web = net.createServer((socket) => {
    socket.on('error', () => {})
    socket.on('data', (sent) => {
      const [, path] = sent.toString('latin1').match(/^[A-Z]+ \/(\S+)/) ?? []
      if (path) caught.push({ kind: 'request', what: path })
      socket.end('HTTP/1.1 200 OK\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
    })
  })
  await Promise.all([new Promise((ready) => { dns.bind(53, '127.0.0.1', ready) }), new Promise((ready) => { web.listen(PORT, '127.0.0.1', ready) })])
  writeFileSync('/etc/resolv.conf', 'nameserver 127.0.0.1\n')

  await lookup(`works-net.${ZONE}`).catch(() => {})
  await fetch(`http://${ADDRESS}/works-net`)
  const out = (label) => {
    const of = (kind) => [...new Set(caught.filter((c) => c.kind === kind && c.what.endsWith(`-${label}`)).map((c) => c.what.slice(0, -label.length - 1)))].sort()
    return { lookups: of('lookup'), requests: of('request') }
  }
  const own = out('net')
  if (!own.lookups.length || !own.requests.length) throw new Error('The net has a hole: it caught nothing of its own test')
  return out
}
