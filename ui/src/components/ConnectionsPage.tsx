import { useState } from "react";
import type { Service, Settings } from "../protocol";
import type { Connection } from "../state";

// Only the owner connects, ticks and disconnects. Everything a service says about its tools (name,
// description, claim) is shown as plain text: it is not checked.

export interface ConnectionActions {
  add: (target: string, token: string) => void;
  confirm: (id: string, token: string) => void;
  tick: (service: string, tool: string, version: string, on: boolean) => void;
  remove: (service: string) => void;
  signIn: (service: string) => void;
  signInConfirm: (id: string) => void;
  signInCancel: () => void;
}

interface Props {
  settings: Settings | null;
  conn: Connection;
  running: boolean;
  connecting: boolean;
  pending: { id: string; host: string; url: string } | null;
  signingIn: string;
  pendingSignin: { id: string; name: string; host: string; signInHost: string } | null;
  onSigninCancel: () => void;
  actions: ConnectionActions;
  onCancel: () => void;
}

/** A token field: hidden, never filled in by the browser, cleared once it was sent. */
function TokenForm({ label, optional, off, onSend }: {
  label: string;
  optional?: boolean;
  off: boolean;
  onSend: (token: string) => void;
}) {
  const [token, setToken] = useState("");
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        onSend(token.trim());
        setToken("");
      }}
    >
      <input
        type="password"
        autoComplete="off"
        aria-label={label}
        placeholder={optional ? "Token (empty for none)" : "Token"}
        value={token}
        maxLength={4096}
        onChange={(e) => setToken(e.target.value)}
      />
      <button type="submit" className="quiet" disabled={off || (!optional && !token.trim())}>
        Connect
      </button>
    </form>
  );
}

type PendingSignin = Props["pendingSignin"];

/** Both hosts, before the browser is opened. */
function Confirm({ asked, off, actions, onCancel }: {
  asked: NonNullable<PendingSignin>;
  off: boolean;
  actions: ConnectionActions;
  onCancel: () => void;
}) {
  return (
    <div className="confirm" role="group" aria-label={`Confirm the sign-in to ${asked.name}`}>
      <p>
        Ghost will send requests to <code>{asked.host}</code>. You sign in on <code>{asked.signInHost}</code>, on its
        own page in your browser.
      </p>
      <button type="button" className="quiet" disabled={off} onClick={() => actions.signInConfirm(asked.id)}>
        Open the sign-in page
      </button>
      <button type="button" className="quiet" onClick={onCancel}>
        Cancel
      </button>
    </div>
  );
}

function Card({ service: s, off, actions, asked, onCancel }: {
  service: Service;
  off: boolean;
  actions: ConnectionActions;
  asked: PendingSignin;
  onCancel: () => void;
}) {
  const signIn = (label: string) => (
    <button type="button" className="quiet" disabled={off} onClick={() => actions.signIn(s.id)}>
      {label}
    </button>
  );
  const confirm = asked?.name === s.name && <Confirm asked={asked} off={off} actions={actions} onCancel={onCancel} />;
  return (
    <section className="group folders service" aria-label={s.name}>
      <h2>
        {s.name} {s.connected && <span className="badge badge-on">Connected</span>}
      </h2>
      <p className="hint">
        {s.about} <code>{s.host}</code>
      </p>
      {s.connected ? (
        <>
          <ul className="paths">
            {s.tools.map((t) => (
              <li key={t.name}>
                <label>
                  <input
                    type="checkbox"
                    checked={t.ticked}
                    disabled={off || t.unusable}
                    onChange={(e) => actions.tick(s.id, t.name, t.version, e.target.checked)}
                  />
                  <code>{t.name}</code>
                  <small>
                    The service says it {t.claim}.{t.changed && " It changed: read it, then tick it again."}
                    {t.unusable && " The service no longer offers it, or Ghost cannot use it now."}
                  </small>
                  <small>Arguments (* required): {t.arguments.join(", ") || "none"}</small>
                  <small className="about">{t.description}</small>
                  {t.cut && <small>The service sent a longer description; this is all that is used.</small>}
                </label>
              </li>
            ))}
          </ul>
          {s.left_out > 0 && (
            <p className="hint">
              Tools of this service that Ghost cannot use (an unusual name or form, or too large): {s.left_out}.
            </p>
          )}
          {s.expired && (
            <p className="hint">
              The sign-in has ended. {signIn("Sign in again")}
            </p>
          )}
          {confirm}
          <button type="button" className="quiet" disabled={off} onClick={() => actions.remove(s.id)}>
            Disconnect
          </button>
          {s.signed_in && <p className="hint">Disconnecting also asks {s.name} to cancel the access.</p>}
          {s.has_token && <p className="hint">Disconnecting deletes the token here. Delete it at the service too.</p>}
        </>
      ) : (
        <>
          {s.how && <p className="hint">{s.how}</p>}
          {s.needs_token && (
            <TokenForm label={`Token for ${s.name}`} off={off} onSend={(token) => actions.add(s.id, token)} />
          )}
          {s.sign_in_host && signIn(s.needs_token ? "Sign in instead" : "Connect")}
          {!s.needs_token && !s.sign_in_host && (
            <button type="button" className="quiet" disabled={off} onClick={() => actions.add(s.id, "")}>
              Connect
            </button>
          )}
          {confirm}
        </>
      )}
    </section>
  );
}

export function ConnectionsPage(props: Props) {
  const { settings, conn, running, connecting, pending, actions, onCancel, signingIn, pendingSignin } = props;
  const [url, setUrl] = useState("");
  const off = running || connecting || signingIn !== "" || conn !== "open";
  return (
    <div className="settings">
      <h1>Connections</h1>
      <p className="lead">
        Services Ghost can use for you. You are asked about every call, with everything it sends.
        {running && " Connections can be changed when the task has ended."}
      </p>
      {connecting && <p role="status">Connecting...</p>}
      {signingIn && (
        <div className="confirm" role="status">
          <p>Waiting for you to allow Ghost on the {signingIn} page in your browser.</p>
          <button type="button" className="quiet" onClick={actions.signInCancel}>
            Cancel
          </button>
        </div>
      )}
      {settings?.services.map((s) => (
        <Card
          key={s.id}
          service={s}
          off={off}
          actions={actions}
          asked={pendingSignin}
          onCancel={props.onSigninCancel}
        />
      ))}
      <section className="group folders" aria-label="Your own server">
        <h2>Your own server</h2>
        <p className="hint">An MCP server at an https address. All its tools start unticked.</p>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (url.trim()) actions.add(url.trim(), "");
          }}
        >
          <input
            aria-label="Server address"
            placeholder="https://host.name/path"
            value={url}
            maxLength={500}
            onChange={(e) => setUrl(e.target.value)}
          />
          <button type="submit" className="quiet" disabled={off || !url.trim()}>
            Add server
          </button>
        </form>
        {pending && (
          <div className="confirm" role="group" aria-label="Confirm the server">
            <p>
              Connect the server at <code>{pending.host}</code>? Ghost will send requests to <code>{pending.url}</code>
            </p>
            <TokenForm
              label="Token for your server"
              optional
              off={off}
              onSend={(token) => {
                actions.confirm(pending.id, token);
                setUrl("");
              }}
            />
            <button type="button" className="quiet" onClick={onCancel}>
              Cancel
            </button>
          </div>
        )}
      </section>
    </div>
  );
}
