/* Tiny Supabase client (REST + auth + storage). No dependencies. */
(function () {
  const g = k => { try { return localStorage.getItem(k) } catch (e) { return null } };
  const s = (k, v) => { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, v) } catch (e) {} };
  const SB = {
    url: "", key: "", session: null,
    init(url, key) {
      this.url = (url || "").replace(/\/$/, ""); this.key = key || "";
      try { this.session = JSON.parse(g("sb_session") || "null") } catch (e) { this.session = null }
      return this.ok;
    },
    get ok() { return !!(this.url && this.key) },
    headers(auth, extra) {
      const tok = auth && this.session ? this.session.access_token : this.key;
      return Object.assign({ apikey: this.key, Authorization: "Bearer " + tok, "Content-Type": "application/json" }, extra || {});
    },
    expiring() { return this.session && this.session.expires_at && this.session.expires_at * 1000 - Date.now() < 60000 },
    setSession(x) {
      if (x && x.expires_in && !x.expires_at) x.expires_at = Math.floor(Date.now() / 1000) + x.expires_in;
      this.session = x; s("sb_session", x ? JSON.stringify(x) : null);
    },
    async req(method, path, body, o) {
      o = o || {};
      const auth = o.auth !== false;
      if (auth && this.session && this.expiring()) await this.refresh().catch(() => {});
      const r = await fetch(this.url + path, {
        method, headers: this.headers(auth, o.prefer ? { Prefer: o.prefer } : {}),
        body: body === undefined ? undefined : JSON.stringify(body)
      });
      if (r.status === 401 && auth && this.session && !o.retried) {
        try { await this.refresh() } catch (e) { this.setSession(null); throw new Error("Session expired, please log in again") }
        return this.req(method, path, body, Object.assign({}, o, { retried: true }));
      }
      const txt = await r.text(); let data = null;
      try { data = txt ? JSON.parse(txt) : null } catch (e) { data = txt }
      if (!r.ok) {
        const e = new Error((data && (data.message || data.msg || data.error_description || data.error)) || r.statusText);
        e.status = r.status; e.data = data; throw e;
      }
      return data;
    },
    select(table, q) { return this.req("GET", "/rest/v1/" + table + (q ? "?" + q : "")) },
    insert(table, row) { return this.req("POST", "/rest/v1/" + table, row, { prefer: "return=representation" }) },
    update(table, q, patch) { return this.req("PATCH", "/rest/v1/" + table + "?" + q, patch, { prefer: "return=representation" }) },
    remove(table, q) { return this.req("DELETE", "/rest/v1/" + table + "?" + q, undefined, { prefer: "return=minimal" }) },
    rpc(fn, args) { return this.req("POST", "/rest/v1/rpc/" + fn, args || {}) },
    async _auth(path, body) {
      const r = await fetch(this.url + path, { method: "POST", headers: { apikey: this.key, "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error_description || d.msg || d.message || "Request failed");
      return d;
    },
    async signIn(email, password) { const d = await this._auth("/auth/v1/token?grant_type=password", { email, password }); this.setSession(d); return d },
    async signUp(email, password) {
      const d = await this._auth("/auth/v1/signup", { email, password });
      if (d.access_token) { this.setSession(d); return { confirm: false } }
      return { confirm: true };
    },
    async refresh() {
      if (!this.session || !this.session.refresh_token) throw new Error("no session");
      const d = await this._auth("/auth/v1/token?grant_type=refresh_token", { refresh_token: this.session.refresh_token });
      this.setSession(d); return d;
    },
    signOut() { this.setSession(null) },
    user() { return this.session && this.session.user || null },
    publicUrl(bucket, path) { return this.url + "/storage/v1/object/public/" + bucket + "/" + path },
    async uploadImage(bucket, path, blob) {
      if (this.session && this.expiring()) await this.refresh().catch(() => {});
      const r = await fetch(this.url + "/storage/v1/object/" + bucket + "/" + path, {
        method: "POST",
        headers: { apikey: this.key, Authorization: "Bearer " + this.session.access_token, "Content-Type": blob.type || "image/jpeg" },
        body: blob
      });
      if (!r.ok) { const d = await r.json().catch(() => ({})); throw new Error(d.message || d.error || "Upload failed") }
      return this.publicUrl(bucket, path);
    }
  };
  window.SB = SB;
})();
