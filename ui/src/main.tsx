import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./style.css";

// The launch token arrives in the part of the address after "#", which the browser never sends
// to the server. Read it once, take it out of the address bar and keep it in memory only.
function takeToken(): string | null {
  const m = /^#t=([A-Za-z0-9_-]{16,128})$/.exec(window.location.hash);
  if (window.location.hash) {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }
  return m ? m[1] : null;
}

const root = document.getElementById("root");
if (root) createRoot(root).render(<App token={takeToken()} />);
