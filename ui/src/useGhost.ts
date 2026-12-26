// The one WebSocket to the local server, and the state built from it.

import { useCallback, useEffect, useReducer, useRef } from "react";
import { parseServerMessage, type ClientMessage, type ScheduleKind } from "./protocol";
import { initialState, reduce, type Approval } from "./state";

const CLOSED_WHY: Record<number, string> = {
  4001: "Another page took over this Ghost session.",
  1012: "Ghost was stopped.",
};

export function useGhost(token: string | null) {
  const [state, dispatch] = useReducer(reduce, token, initialState);
  const socket = useRef<WebSocket | null>(null);

  useEffect(() => {
    if (!token) return;
    const ws = new WebSocket(`ws://${window.location.host}/ws`);
    socket.current = ws;
    let broken = "";
    ws.onopen = () => {
      ws.send(JSON.stringify({ type: "hello", token } satisfies ClientMessage));
      dispatch({ type: "open" });
    };
    ws.onmessage = (ev) => {
      const msg = typeof ev.data === "string" ? parseServerMessage(ev.data) : null;
      if (msg === null) {
        broken = "The server sent something unexpected, so the page closed the connection.";
        ws.close();
        return;
      }
      dispatch({ type: "message", msg, now: Date.now() });
    };
    ws.onclose = (ev) => {
      const why = broken || CLOSED_WHY[ev.code] || "The connection to Ghost closed.";
      dispatch({ type: "closed", why, now: Date.now() });
    };
    return () => ws.close();
  }, [token]);

  const send = useCallback((msg: ClientMessage) => {
    const ws = socket.current;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
  }, []);

  const start = useCallback(
    (task: string, followUp: boolean) => {
      dispatch({ type: "start", text: task, followUp, now: Date.now() });
      send({ type: "start", task, follow_up: followUp });
    },
    [send],
  );
  const stop = useCallback(() => {
    dispatch({ type: "stopping" });
    send({ type: "stop" });
  }, [send]);
  /** Asks for one; what would go back comes as a question to approve. */
  const undo = useCallback(
    (taskId: string, text: string, chat: number) => {
      dispatch({ type: "undo", chat, text, now: Date.now() });
      send({ type: "undo", task_id: taskId });
    },
    [send],
  );
  const answer = useCallback(
    (a: Approval, approve: boolean) => send({ type: "answer", id: a.id, ops_hash: a.opsHash, approve }),
    [send],
  );

  const addFolder = useCallback((path: string) => send({ type: "folder_add", path }), [send]);
  const confirmFolder = useCallback((id: string) => send({ type: "folder_confirm", id }), [send]);
  const removeFolder = useCallback((path: string) => send({ type: "folder_remove", path }), [send]);

  const connections = {
    add: (target: string, token: string) => send({ type: "connection_add", target, token }),
    confirm: (id: string, token: string) => send({ type: "connection_confirm", id, token }),
    tick: (service: string, tool: string, version: string, on: boolean) =>
      send({ type: "connection_tick", service, tool, version, on }),
    remove: (service: string) => send({ type: "connection_remove", service }),
    signIn: (service: string) => send({ type: "connection_signin", service }),
    signInConfirm: (id: string) => send({ type: "connection_signin_confirm", id }),
    signInCancel: () => send({ type: "connection_signin_cancel" }),
  };
  const folders = { add: addFolder, confirm: confirmFolder, remove: removeFolder };
  // saved tasks and schedules: the page sends ids, and for a new schedule the owner's own words
  const saved = {
    resume: (task_id: string) => send({ type: "resume", task_id }),
    forget: (task_id: string) => send({ type: "delete_task", task_id }),
    add: (task: string, kind: ScheduleKind, time: string, date: string, weekday: number) =>
      send({ type: "schedule_add", task, kind, time, date, weekday }),
    set: (id: string, on: boolean) => send({ type: "schedule_set", id, on }),
    remove: (id: string) => send({ type: "schedule_delete", id }),
    run: (id: string) => send({ type: "schedule_run", id }),
  };

  return { state, dispatch, start, stop, undo, answer, folders, connections, saved };
}
