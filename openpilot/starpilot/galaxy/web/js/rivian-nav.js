// Follow Rivian Navigation: Rivian sign-in, status and sign-out on the Vehicle page of a Rivian.
// The password and the 2FA code are sent once and never kept: not in the feed, not in the page state after sending.
import { abortable, connectionError } from "./polling.js"
import { reactive } from "../vendor/vue/vue.esm-browser.js"
import { GxNotice } from "./notice.js"

const STEPS = ["idle", "busy", "otp", "vehicle"]
const POLL_MS = 3000
const HIDDEN_POLL_MS = 60000      // not a Rivian: nothing is shown, so only look again once a minute
const READ_TIMEOUT_MS = 8000
const SIGN_IN_TIMEOUT_MS = 90000  // a sign-in step waits on Rivian: up to three requests of 20 s each on the comma

export function validRivianNav(data) {
  if (data?.version !== 1 || typeof data.visible !== "boolean" || typeof data.parked !== "boolean" || typeof data.local !== "boolean") return false
  if (!data.visible) return true
  const login = data.login
  return typeof data.enabled === "boolean" && typeof data.signedIn === "boolean" &&
    typeof data.status === "string" && data.status.length <= 32 && typeof data.summary === "string" && data.summary.length <= 600 &&
    typeof data.account === "string" && data.account.length <= 64 && typeof data.vehicleName === "string" && data.vehicleName.length <= 64 &&
    (data.lastFeedSeconds === null || Number.isInteger(data.lastFeedSeconds) && data.lastFeedSeconds >= 0) &&
    (data.lastError === null || typeof data.lastError === "string" && data.lastError.length <= 200) &&
    (data.message === undefined || typeof data.message === "string" && data.message.length <= 200) &&
    !!login && STEPS.includes(login.step) &&
    (login.step !== "otp" || typeof login.sentTo === "string" && login.sentTo.length <= 128) &&
    (login.step !== "vehicle" || Array.isArray(login.vehicles) && login.vehicles.length >= 1 && login.vehicles.length <= 16 &&
      login.vehicles.every((name) => typeof name === "string" && name.length <= 64))
}

export function lastHeard(seconds) {
  if (seconds === null || seconds === undefined) return "Not yet"
  if (seconds < 90) return "Just now"
  if (seconds < 5400) return `${Math.round(seconds / 60)} minutes ago`
  if (seconds < 172800) return `${Math.round(seconds / 3600)} hours ago`
  return `${Math.round(seconds / 86400)} days ago`
}

export class RivianNavFeed {
  constructor({ publish, unauthorized = () => {}, fetcher = (...args) => fetch(...args),
                later = (fn, ms) => setTimeout(fn, ms), cancelTimer = (id) => clearTimeout(id) }) {
    Object.assign(this, { publish, unauthorized, fetcher, later, cancelTimer })
    this.active = false
    this.generation = 0
    this.request = null
    this.timer = null
    this.pollTimer = null
    this.data = null
    this.busy = false
    this.error = ""
    this.message = ""
  }

  emit() { this.publish({ data: this.data, busy: this.busy, error: this.error, message: this.message }) }
  stop() {
    this.active = false
    this.generation++
    this.request?.abort()
    if (this.timer !== null) this.cancelTimer(this.timer)
    if (this.pollTimer !== null) this.cancelTimer(this.pollTimer)
    this.request = this.timer = this.pollTimer = null
    this.data = null
    this.busy = false
    this.error = this.message = ""
    this.emit()
  }
  start() { this.stop(); this.active = true; return this.refresh() }
  schedulePoll() {
    if (!this.active || this.pollTimer !== null) return
    this.pollTimer = this.later(() => { this.pollTimer = null; this.refresh() }, this.data && !this.data.visible ? HIDDEN_POLL_MS : POLL_MS)
  }

  // One request at a time. A status read never interrupts a sign-in step, and a sign-in step replaces a status read.
  async run(body = null) {
    if (!this.active) return null
    if (this.request) {
      if (body === null || this.busy) return null
      this.request.abort()
      this.generation++
      this.cancelTimer(this.timer)
      this.request = this.timer = null
    }
    if (this.pollTimer !== null) this.cancelTimer(this.pollTimer)
    this.pollTimer = null
    const generation = this.generation
    const request = new AbortController()
    this.request = request
    this.busy = body !== null
    if (this.busy) { this.error = this.message = ""; this.emit() }
    this.timer = this.later(() => {
      if (!this.active || this.generation !== generation || this.request !== request) return
      this.request = this.timer = null
      this.generation++
      this.busy = false
      request.abort()
      this.error = body === null ? "Rivian navigation status could not connect. Reconnecting automatically…" :
        "The comma did not answer in time. Check the status below before trying again."
      this.emit()
      this.schedulePoll()
    }, body === null ? READ_TIMEOUT_MS : SIGN_IN_TIMEOUT_MS)
    try {
      const response = await abortable(request.signal, () => this.fetcher(body === null ? "./api/rivian-nav" : "./api/rivian-nav/action", {
        credentials: "same-origin", cache: "no-store", signal: request.signal,
        ...(body === null ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }) }))
      if (!this.active || this.generation !== generation || this.request !== request || request.signal.aborted) return null
      const result = await abortable(request.signal, () => response.json())
      if (!this.active || this.generation !== generation || this.request !== request || request.signal.aborted) return null
      if (response.status === 401 || response.status === 503 && ["setup_required", "access_unavailable"].includes(result?.code)) {
        this.stop(); this.unauthorized(); return null
      }
      if (!response.ok) throw new Error(typeof result?.error === "string" && result.error.length <= 300 ? result.error : "Rivian navigation is unavailable.")
      if (!validRivianNav(result)) throw new Error("Rivian navigation sent a status this page does not understand. Refresh the page.")
      this.data = result
      this.error = ""
      if (body !== null) this.message = result.message || ""
      return result
    } catch (error) {
      if (this.active && this.generation === generation && this.request === request) {
        this.error = connectionError(error, "Rivian navigation could not connect. Reconnecting automatically…")
      }
      return null
    } finally {
      if (this.generation === generation && this.request === request) {
        this.cancelTimer(this.timer)
        this.request = this.timer = null
        this.busy = false
        this.emit()
        this.schedulePoll()
      }
    }
  }

  refresh() { return this.run() }
  signIn(email, password) { return this.run({ action: "signIn", email, password }) }
  code(code) { return this.run({ action: "code", code }) }
  vehicle(index) { return this.run({ action: "vehicle", index }) }
  cancel() { return this.run({ action: "cancel" }) }
  signOut() { return this.run({ action: "signOut" }) }
}

export const RivianNavPage = {
  props: { mode: String, unauthorized: Function },
  components: { GxNotice },
  setup(props) {
    const state = reactive({ data: null, busy: false, error: "", message: "", email: "", password: "", code: "" })
    const feed = new RivianNavFeed({ publish: (update) => Object.assign(state, update), unauthorized: () => props.unauthorized?.() })
    return { state, feed }
  },
  computed: {
    step() { return this.state.data?.login?.step || "idle" },
    canSignIn() { return !!this.state.data?.local && !!this.state.data?.parked },
    heard() { return lastHeard(this.state.data?.lastFeedSeconds) },
  },
  mounted() { if (this.mode === "local") this.feed.start() },
  beforeUnmount() { this.feed.stop(); this.state.password = this.state.code = "" },
  methods: {
    signIn() {
      const { email, password } = this.state
      this.state.password = ""  // sent once; never left in the page
      if (email.trim() && password) this.feed.signIn(email.trim(), password)
    },
    sendCode() {
      const code = this.state.code
      this.state.code = ""
      if (code.trim()) this.feed.code(code.trim())
    },
  },
  template: `<section v-if="mode === 'local' && state.data?.visible" class="gx-card" aria-label="Rivian navigation">
    <div class="gx-section__header"><i class="bi bi-signpost-2" aria-hidden="true"></i><span class="gx-section__title">Rivian navigation</span></div><div class="gx-panel gx-stack">
      <p>Follow Rivian Navigation sends the next stop of a route you start on the Rivian's screen to StarPilot navigation. Sign in here with a Rivian account that can see this vehicle, then turn on Follow Rivian Navigation in Vehicle settings below.</p>
      <GxNotice v-if="state.error" tone="danger">{{ state.error }}</GxNotice>
      <GxNotice v-if="state.message" tone="success">{{ state.message }}</GxNotice>
      <GxNotice :tone="['sessionEnded', 'error'].includes(state.data.status) ? 'warn' : 'info'" :busy="state.busy">{{ state.busy ? 'Talking to Rivian…' : state.data.summary }}</GxNotice>
      <template v-if="state.data.signedIn">
        <div class="gx-row gx-row--borderless"><span class="gx-row__info gx-row__label">Account</span><span translate="no">{{ state.data.account || 'Signed in' }}</span></div>
        <div class="gx-row gx-row--borderless"><span class="gx-row__info gx-row__label">Vehicle</span><span translate="no">{{ state.data.vehicleName }}</span></div>
        <div class="gx-row gx-row--borderless"><span class="gx-row__info gx-row__label">Last heard from Rivian</span><span>{{ heard }}</span></div>
        <div v-if="state.data.lastError" class="gx-row gx-row--borderless"><span class="gx-row__info gx-row__label">Last problem</span><span>{{ state.data.lastError }}</span></div>
        <div class="gx-actions"><button type="button" class="gx-btn gx-btn--tonal" :disabled="state.busy" @click="feed.signOut()">Sign out of Rivian</button></div>
        <p class="gx-note">Signing out deletes the saved Rivian session from the comma. To use another vehicle or account, sign out and sign in again.</p>
      </template>
      <template v-else>
        <p v-if="!state.data.local" class="gx-note">Rivian sign-in is only offered on a direct connection to the comma over your own Wi-Fi or its hotspot, not through remote access.</p>
        <p v-else-if="!state.data.parked" class="gx-note">Park the car to sign in to Rivian.</p>
        <form v-if="step === 'idle' || step === 'busy'" class="gx-stack" @submit.prevent="signIn()">
          <label class="gx-stack">Rivian email<input class="gx-field" type="email" v-model="state.email" maxlength="254" autocomplete="username" autocapitalize="none" spellcheck="false" required :disabled="state.busy || !canSignIn"></label>
          <label class="gx-stack">Rivian password<input class="gx-field" type="password" v-model="state.password" maxlength="256" autocomplete="off" required :disabled="state.busy || !canSignIn"></label>
          <div class="gx-actions"><button type="submit" class="gx-btn" :disabled="state.busy || !canSignIn || step === 'busy' || !state.email.trim() || !state.password">Sign in to Rivian</button></div>
        </form>
        <form v-else-if="step === 'otp'" class="gx-stack" @submit.prevent="sendCode()">
          <p>Enter the code Rivian sent to <span translate="no">{{ state.data.login.sentTo || 'your phone or email' }}</span>.</p>
          <label class="gx-stack">Verification code<input class="gx-field" type="text" inputmode="numeric" v-model="state.code" maxlength="16" autocomplete="one-time-code" required :disabled="state.busy || !canSignIn"></label>
          <div class="gx-actions"><button type="submit" class="gx-btn" :disabled="state.busy || !canSignIn || !state.code.trim()">Verify</button>
            <button type="button" class="gx-btn gx-btn--tonal" :disabled="state.busy" @click="feed.cancel()">Cancel</button></div>
        </form>
        <div v-else-if="step === 'vehicle'" class="gx-stack">
          <p>Which vehicle should the comma follow?</p>
          <div class="gx-actions"><button v-for="(name, index) in state.data.login.vehicles" :key="index" type="button" class="gx-btn gx-btn--tonal" :disabled="state.busy || !canSignIn" @click="feed.vehicle(index)"><span translate="no">{{ name }}</span></button>
            <button type="button" class="gx-btn gx-btn--tonal" :disabled="state.busy" @click="feed.cancel()">Cancel</button></div>
        </div>
        <p class="gx-note">Your password and the code go to Rivian and are not saved. Only the session Rivian returns is kept, in a file on the comma that only the comma can read. Galaxy on your local network is not encrypted: sign in on a network you trust, or over SSH instead.</p>
      </template>
    </div>
  </section>`,
}
