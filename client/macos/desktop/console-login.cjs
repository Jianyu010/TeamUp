const {setTimeout: delay} = require("node:timers/promises");
const {requestPrivateLogin, requestPrivatePassword, requestPrivateForget} = require("./console-protocol.cjs");

const grantPattern = /^[A-Za-z0-9_-]{43}$/;
const restoreTimeout = 35_000;
const restoreRetryDelay = 2_000;
// Why a direct origin could not be used (#572). The same fixed classes as the
// destination allowlist in settings.cjs, which is packaged at another path.
const directFailures = new Set(["connection_failed", "certificate_untrusted", "server_unavailable"]);

function createDesktopLogin(keychain, profile) {
  const endpoints = new WeakMap();
  let pending = Promise.resolve();
  let lastEndpoint;
  let automaticSignInBlocked = false;

  function entry(endpoint) {
    if (!endpoints.has(endpoint)) endpoints.set(endpoint, {});
    return endpoints.get(endpoint);
  }

  function run(operation) {
    const attempt = pending.then(operation);
    pending = attempt.catch(() => {});
    return attempt;
  }

  async function restoreSaved(endpoint, current, cancellation) {
    try {
      current.retryUnavailable = false;
      const {result: state} = await requestPrivateLogin(endpoint, undefined, cancellation);
      if (cancellation.aborted) return;
      current.supported = state.offline_supported === true;
      if (state.state !== "sign_in_required" && state.state !== "ready") return;
      if (typeof state.remember_scope !== "string" || (state.state === "ready" && !current.supported)) {
        current.rememberIssue = undefined;
        current.grant = undefined;
        return;
      }
      let saved;
      try {
        saved = await keychain.get(profile, cancellation);
      } catch (error) {
        if (!cancellation.aborted) {
          current.rememberIssue = ["locked", "denied", "timeout"].includes(error?.reason)
            ? error.reason : "unavailable";
        }
        return;
      }
      if (cancellation.aborted) return;
      current.rememberIssue = undefined;
      current.grant = undefined;
      current.needsCredentials = false;
      if (!saved) return;
      if (saved.scope !== state.remember_scope) {
        current.rememberIssue = "scope_changed";
        return;
      }
      current.grant = current.supported ? saved.offlineGrant : undefined;
      current.needsCredentials = Boolean(current.grant && !saved.password);
      if (current.paused || state.state !== "sign_in_required" || !saved.password) return;
      const credentials = {
        username: saved.username,
        password: saved.password,
        remember_scope: saved.scope,
        ...(current.supported ? {remember_offline: true} : {}),
      };
      const signal = AbortSignal.any([cancellation, AbortSignal.timeout(restoreTimeout)]);
      while (!signal.aborted) {
        const result = await run(async () => {
          signal.throwIfAborted();
          return requestPrivateLogin(endpoint, credentials, signal, current.grant);
        });
        if (cancellation.aborted) return;
        if (result.result.state === "profile_unavailable") {
          current.grant = undefined;
        } else if (result.status === 401 && result.result.state === "wrong_credentials") {
          current.needsCredentials = Boolean(current.grant);
          await run(async () => {
            if (cancellation.aborted) return;
            if (current.grant) await keychain.put(profile, {scope: saved.scope, offlineGrant: current.grant});
            else await keychain.forget(profile);
          });
        } else if (result.result.state === "ready" && grantPattern.test(result.result.offline_grant ?? "")) {
          const grant = result.result.offline_grant;
          current.grant = grant;
          if (grant !== saved.offlineGrant) {
            await run(async () => {
              if (!cancellation.aborted) await keychain.put(profile, {...saved, offlineGrant: grant});
            });
          }
        }
        current.retryUnavailable = result.status === 503 && result.result.state === "unavailable";
        if (!current.retryUnavailable) return;
        await delay(restoreRetryDelay, undefined, {signal});
      }
    } catch {
      // The interactive form remains available if the saved sign-in cannot run.
    }
  }

  function restore(endpoint) {
    if (!endpoint.loginSocket) return;
    if (lastEndpoint && lastEndpoint !== endpoint) entry(lastEndpoint).controller?.abort();
    lastEndpoint = endpoint;
    const current = entry(endpoint);
    if (current.terminal || automaticSignInBlocked) return;
    if (current.changingPassword) {
      current.restorePending = true;
      return;
    }
    if (current.restoring) return current.restoring;
    const controller = new AbortController();
    current.controller = controller;
    current.restoring = restoreSaved(endpoint, current, controller.signal).finally(() => {
      if (current.controller === controller) {
        current.controller = undefined;
        current.restoring = undefined;
      }
    });
    return current.restoring;
  }

  return {
    restore,
    setPaused(endpoint, paused) {
      const current = entry(endpoint);
      if (Boolean(current.paused) === paused) return;
      current.paused = paused;
      const previous = current.restoring;
      current.controller?.abort();
      if (previous) void previous.then(() => restore(endpoint));
      else void restore(endpoint);
    },
    grant(endpoint) {
      return entry(endpoint).grant;
    },
    workspace(endpoint, status, snapshot) {
      const current = entry(endpoint);
      const signInRequired = status === 409 && snapshot.state === "sign_in_required";
      if (signInRequired && ["offline_expired", "session_revoked"].includes(snapshot.reason)) {
        current.terminal = true;
        automaticSignInBlocked = true;
        current.controller?.abort();
        current.grant = undefined;
        return null;
      }
      if (snapshot.connection === "live") {
        current.online = true;
        current.renewalRequested = false;
        current.needsCredentials = false;
      }
      const renewal = snapshot.reauthenticate === true && (status === 200 || current.online);
      const retry = snapshot.connection === "connecting" && current.retryUnavailable &&
        snapshot.offline_expires_at * 1000 > Date.now();
      if (current.paused || automaticSignInBlocked) return null;
      if (current.rememberIssue) {
        if (signInRequired) current.grant = undefined;
        return null;
      }
      if (renewal && !current.renewalRequested) {
        current.renewalRequested = true;
        if (signInRequired) current.grant = undefined; // Older Clients clear revoked grants.
        void restore(endpoint);
      } else if (retry && !current.restoring) {
        void restore(endpoint);
      }
      if (signInRequired && current.restoring) return {rooms: [], sessions: [], connection: "connecting"};
      if (snapshot.connection === "connecting" && current.needsCredentials) return {...snapshot, reauthenticate: true};
      return null;
    },
    async status(endpoint, signal) {
      lastEndpoint = endpoint;
      const {status, result} = await requestPrivateLogin(endpoint, undefined, signal);
      const current = entry(endpoint);
      current.supported = result.offline_supported === true;
      const issue = result.state === "sign_in_required" && !current.terminal &&
        typeof result.remember_scope === "string" && current.rememberIssue;
      return {
        status,
        result: {
          state: result.state, remember_available: typeof result.remember_scope === "string",
          ...(issue ? {remember_issue: issue} : {}),
        },
      };
    },

    signIn(endpoint, {username, password, remember = false}, signal) {
      lastEndpoint = endpoint;
      const current = entry(endpoint);
      current.controller?.abort();
      return run(async () => {
        const {status, result} = await requestPrivateLogin(endpoint, {
          username, password, ...(current.supported ? {remember_offline: remember} : {}),
        }, signal, current.grant);
        const {state, authenticated_scope, offline_grant} = result;
        const view = {state};
        // Why the Server could not be reached (#572): a fixed class, or nothing.
        if (state === "unavailable" && directFailures.has(result.failure)) view.failure = result.failure;
        if (state === "ready" && Object.hasOwn(result, "authenticated_scope")) {
          automaticSignInBlocked = false;
          current.terminal = false;
          current.rememberIssue = undefined;
          current.needsCredentials = false;
          current.grant = undefined;
          try {
            if (remember) {
              if (typeof authenticated_scope !== "string") {
                view.keychain = "save_failed";
              } else {
                const credentials = {username, password, scope: authenticated_scope};
                if (grantPattern.test(offline_grant ?? "")) credentials.offlineGrant = offline_grant;
                await keychain.put(profile, credentials);
                current.grant = credentials.offlineGrant;
              }
            } else {
              await keychain.forget(profile);
            }
          } catch {
            view.keychain = remember ? "save_failed" : "forget_failed";
          }
        } else if (state === "ready" && remember && !current.grant) {
          view.keychain = "save_failed";
        }
        return {status, result: view};
      });
    },

    async changePassword(endpoint, currentPassword, newPassword) {
      const current = entry(endpoint);
      if (current.changingPassword) return "unavailable";
      current.changingPassword = true;
      current.restorePending = Boolean(current.restoring);
      current.controller?.abort();
      try {
        // Let the aborted restore release its slot before a possible retry.
        await current.restoring;
        return await run(async () => {
          const state = await requestPrivatePassword(endpoint, currentPassword, newPassword);
          if (state !== "ready") return state;
          current.terminal = true;
          automaticSignInBlocked = true;
          current.grant = undefined;
          try {
            await keychain.forget(profile);
            return "ready";
          } catch {
            return "forget_failed";
          }
        });
      } finally {
        current.changingPassword = false;
        if (current.restorePending && !current.terminal && lastEndpoint === endpoint) {
          void restore(endpoint);
        }
        current.restorePending = false;
      }
    },

    forget(endpoint = lastEndpoint) {
      automaticSignInBlocked = true;
      const current = endpoint && entry(endpoint);
      current?.controller?.abort();
      return run(async () => {
        automaticSignInBlocked = true;
        const grant = current?.grant;
        if (current) { current.grant = undefined; current.rememberIssue = undefined; }
        try {
          if (endpoint?.loginSocket && (grant || current?.supported ||
              (current?.supported === undefined &&
               (await requestPrivateLogin(endpoint)).result.offline_supported === true))) {
            await requestPrivateForget(endpoint, grant);
          }
        } finally {
          await keychain.forget(profile);
        }
      });
    },
  };
}

module.exports = {createDesktopLogin};
