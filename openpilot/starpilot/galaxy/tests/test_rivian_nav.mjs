// Follow Rivian Navigation in Galaxy: the Vehicle page panel and the mark on a followed destination.
import assert from "node:assert/strict"
import { RivianNavFeed, RivianNavPage, lastHeard, validRivianNav } from "../web/js/rivian-nav.js"
import { VehicleControlsPage } from "../web/js/vehicle-controls.js"
import { NavigationPage, validNavigation } from "../web/js/navigation.js"
import { compile } from "../web/vendor/vue/vue.esm-browser.js"

const PASSWORD = "correct horse battery staple", CODE = "915204"
const hidden = { version: 1, visible: false, parked: true, local: true }
const signedOut = { version: 1, visible: true, parked: true, local: true, enabled: false, signedIn: false, status: "signedOut",
  summary: "Not signed in to Rivian.", account: "", vehicleName: "", lastFeedSeconds: null, lastError: null, login: { step: "idle" } }
const awaitingCode = { ...signedOut, login: { step: "otp", sentTo: "***1234" } }
const choosing = { ...signedOut, login: { step: "vehicle", vehicles: ["Family R1S", "R1T"] } }
const signedIn = { ...signedOut, signedIn: true, enabled: true, status: "following", summary: 'Following "Cabin" from the Rivian\'s navigation.',
  account: "s***@e***.com", vehicleName: "R1T", lastFeedSeconds: 12, message: "Signed in. The comma follows R1T's navigation." }

// ---- what the page accepts from the comma ----
for (const page of [hidden, signedOut, awaitingCode, choosing, signedIn, { ...signedIn, lastError: "StarPilot navigation is off." }]) assert.ok(validRivianNav(page))
for (const page of [null, {}, { ...hidden, version: 2 }, { ...hidden, visible: "no" }, { ...signedOut, login: undefined }, { ...signedOut, login: { step: "token" } },
  { ...signedOut, login: { step: "otp" } }, { ...signedOut, login: { step: "vehicle", vehicles: [] } }, { ...signedOut, login: { step: "vehicle", vehicles: [7] } },
  { ...signedOut, summary: 7 }, { ...signedOut, lastFeedSeconds: -1 }, { ...signedOut, lastFeedSeconds: 1.5 }, { ...signedOut, account: "x".repeat(65) },
  { ...signedOut, lastError: 5 }, { ...signedOut, signedIn: "yes" }]) assert.ok(!validRivianNav(page))

assert.equal(lastHeard(null), "Not yet")
assert.equal(lastHeard(40), "Just now")
assert.equal(lastHeard(600), "10 minutes ago")
assert.equal(lastHeard(7200), "2 hours ago")
assert.equal(lastHeard(4 * 86400), "4 days ago")

// ---- the feed ----
const response = (body, status = 200) => ({ ok: status === 200, status, json: async () => body })
function fixture() {
  const requests = [], states = [], timers = new Map()
  let nextTimer = 0, unauthorized = 0
  const feed = new RivianNavFeed({ publish: (state) => states.push(state), unauthorized: () => { unauthorized++ },
    later: (fn, ms) => { assert.ok([3000, 8000, 60000, 90000].includes(ms), `unexpected ${ms} ms timer`); const id = ++nextTimer; timers.set(id, { fn, ms }); return id },
    cancelTimer: (id) => timers.delete(id),
    fetcher: (url, options) => new Promise((resolve) => requests.push({ url, options, resolve })) })
  async function reply(index, body, status = 200) {
    requests[index].resolve(response(body, status))
    for (let i = 0; i < 12; i++) await Promise.resolve()
  }
  function fire(ms) {
    const entry = [...timers.entries()].find(([, item]) => item.ms === ms)
    assert.ok(entry, `missing ${ms} ms timer`)
    timers.delete(entry[0]); entry[1].fn()
  }
  const has = (ms) => [...timers.values()].some((item) => item.ms === ms)
  return { feed, requests, states, timers, reply, fire, has, get unauthorized() { return unauthorized } }
}

const flow = fixture()
flow.feed.start()
assert.equal(flow.requests[0].url, "./api/rivian-nav")
assert.equal(flow.requests[0].options.method, undefined)
assert.equal(flow.requests[0].options.credentials, "same-origin")
assert.ok(flow.has(8000), "a status read gives up after 8 s")
await flow.reply(0, signedOut)
assert.equal(flow.feed.data.status, "signedOut")
assert.ok(flow.has(3000), "and is read again 3 s later")

flow.feed.signIn("second.driver@example.com", PASSWORD)
assert.equal(flow.requests[1].url, "./api/rivian-nav/action")
assert.equal(flow.requests[1].options.method, "POST")
assert.equal(flow.requests[1].options.headers["Content-Type"], "application/json")
assert.deepEqual(JSON.parse(flow.requests[1].options.body), { action: "signIn", email: "second.driver@example.com", password: PASSWORD })
assert.ok(flow.feed.busy && flow.states.at(-1).busy)
assert.ok(flow.has(90000) && !flow.has(3000), "a sign-in step waits for Rivian, and no status read runs under it")
assert.equal(await flow.feed.refresh(), null, "a status read never interrupts a sign-in step")
assert.equal(await flow.feed.signIn("x@y.z", "again"), null, "and neither does a second sign-in")
assert.equal(flow.requests.length, 2)
assert.ok(!JSON.stringify({ ...flow.feed, fetcher: null }).includes(PASSWORD), "the feed keeps no copy of the password")
await flow.reply(1, awaitingCode)
assert.equal(flow.feed.data.login.step, "otp")
assert.ok(!flow.feed.busy && flow.has(3000))

flow.feed.code(CODE)
assert.deepEqual(JSON.parse(flow.requests[2].options.body), { action: "code", code: CODE })
await flow.reply(2, { error: "That code didn't work. Check it and try again." }, 409)
assert.equal(flow.feed.error, "That code didn't work. Check it and try again.")
assert.equal(flow.feed.data.login.step, "otp", "the page stays on the code step")
flow.feed.code(CODE)
await flow.reply(3, choosing)
assert.equal(flow.feed.error, "")
flow.feed.vehicle(1)
assert.deepEqual(JSON.parse(flow.requests[4].options.body), { action: "vehicle", index: 1 })
await flow.reply(4, signedIn)
assert.equal(flow.feed.message, "Signed in. The comma follows R1T's navigation.")
assert.ok(!JSON.stringify(flow.states).includes(PASSWORD) && !JSON.stringify(flow.states).includes(CODE), "nothing published to the page holds a secret")

flow.fire(3000)
assert.equal(flow.requests[5].url, "./api/rivian-nav")
flow.feed.signOut()
assert.deepEqual(JSON.parse(flow.requests[6].options.body), { action: "signOut" })
assert.equal(flow.requests[5].options.signal.aborted, true, "an action replaces a status read that is under way")
await flow.reply(6, signedOut)
assert.equal(flow.feed.data.signedIn, false)
flow.feed.cancel()
assert.deepEqual(JSON.parse(flow.requests[7].options.body), { action: "cancel" })
await flow.reply(7, { rubbish: true })
assert.match(flow.feed.error, /does not understand/)
assert.equal(flow.feed.data.signedIn, false, "an unreadable reply does not replace the last good status")

// local only, Galaxy session gone, another car, the comma not answering
const refused = fixture()
refused.feed.start()
await refused.reply(0, signedOut)
refused.feed.signIn("a@b.c", PASSWORD)
await refused.reply(1, { error: "Rivian sign-in needs a direct connection to the comma on your local network.", code: "local_only" }, 403)
assert.match(refused.feed.error, /direct connection/)
refused.fire(3000)
await refused.reply(2, { error: "Sign in to Galaxy" }, 401)
assert.equal(refused.unauthorized, 1)
assert.equal(refused.feed.data, null)
assert.equal(refused.timers.size, 0, "a signed-out Galaxy stops polling")

const other = fixture()
other.feed.start()
await other.reply(0, hidden)
assert.ok(other.has(60000) && !other.has(3000), "on another car nothing is shown and the comma is asked once a minute")

const silent = fixture()
silent.feed.start()
await silent.reply(0, signedOut)
silent.feed.signIn("a@b.c", PASSWORD)
silent.fire(90000)
assert.match(silent.feed.error, /did not answer in time/)
assert.ok(!silent.feed.busy && silent.requests[1].options.signal.aborted && silent.has(3000))
silent.feed.stop()
assert.equal(silent.timers.size, 0)
assert.equal(silent.feed.data, null)

// ---- the panel ----
assert.equal(typeof compile(RivianNavPage.template, { decodeEntities: raw => raw }), "function")
assert.match(RivianNavPage.template, /v-if="mode === 'local' && state\.data\?\.visible"/, "nothing is drawn on another car")
assert.match(RivianNavPage.template, /type="password" v-model="state\.password"[^>]*autocomplete="off"/)
assert.match(RivianNavPage.template, /autocomplete="one-time-code"/)
assert.match(RivianNavPage.template, /:disabled="state\.busy \|\| !canSignIn"/)
assert.match(RivianNavPage.template, /not encrypted/, "the page says how the password travels")
assert.doesNotMatch(RivianNavPage.template, /token/i)

const sent = []
const page = { state: { email: " second.driver@example.com ", password: PASSWORD, code: ` ${CODE} ` },
  feed: { signIn: (...args) => sent.push(["signIn", ...args, page.state.password]), code: (...args) => sent.push(["code", ...args, page.state.code]) } }
RivianNavPage.methods.signIn.call(page)
assert.deepEqual(sent[0], ["signIn", "second.driver@example.com", PASSWORD, ""], "the password field is emptied before the request leaves")
RivianNavPage.methods.sendCode.call(page)
assert.deepEqual(sent[1], ["code", CODE, ""])
RivianNavPage.methods.signIn.call(page)
RivianNavPage.methods.sendCode.call(page)
assert.equal(sent.length, 2, "nothing is sent without a password or a code")
assert.equal(RivianNavPage.computed.canSignIn.call({ state: { data: { ...signedOut, local: false } } }), false)
assert.equal(RivianNavPage.computed.canSignIn.call({ state: { data: { ...signedOut, parked: false } } }), false)
assert.equal(RivianNavPage.computed.canSignIn.call({ state: { data: signedOut } }), true)
assert.equal(RivianNavPage.computed.step.call({ state: { data: null } }), "idle")
let started = 0
RivianNavPage.mounted.call({ mode: "preview", feed: { start: () => started++ } })
assert.equal(started, 0, "the preview site never asks a comma")
const leaving = { state: { password: PASSWORD, code: CODE }, feed: { stop() {} } }
RivianNavPage.beforeUnmount.call(leaving)
assert.deepEqual(leaving.state, { password: "", code: "" })

// ---- where it sits, and the mark on a followed destination ----
assert.equal(VehicleControlsPage.components.RivianNavPage, RivianNavPage)
assert.match(VehicleControlsPage.template, /<RivianNavPage :mode="mode" :unauthorized="unauthorized" \/>\s*<SettingsPage ref="vehicleSettings"/,
  "next to the vehicle settings that hold the Follow Rivian Navigation toggle")
assert.equal(typeof compile(VehicleControlsPage.template, { decodeEntities: raw => raw }), "function")

const navigation = { enabled: true, isMetric: false, hasKey: true, favorites: [], status: "waitingForLocation", instruction: null, route: [], revision: "a",
  destination: { id: "abc", name: "Cabin", latitude: 45.5, longitude: -122.6, source: "rivian" } }
assert.ok(validNavigation(navigation), "a followed destination is a valid destination")
assert.match(NavigationPage.template, /v-if="data\.destination\.source === 'rivian'"[^>]*>.*From the Rivian's navigation/)
assert.equal(typeof compile(NavigationPage.template, { decodeEntities: raw => raw }), "function")
