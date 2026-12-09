import { randomUUID } from "node:crypto";

const safeText = (v, max) =>
  typeof v === "string" && v.length > 0 && v.length <= max;
export function questionBroker(send, active) {
  const pending = new Map();
  const fail = (code) => {
    throw Object.assign(new Error(code), { code });
  };
  return {
    attach(ctx) {
      ctx.on("user-questions/request", (req, next) => {
        const session = req.agent?.session?.id,
          run = active.get(session);
        if (!run || req.wait?.timed || req.questions?.some((q) => q.intent))
          return next();
        const qs = req.questions;
        if (
          req.signal?.aborted ||
          pending.size >= 128 ||
          !Array.isArray(qs) ||
          !qs.length ||
          qs.length > 12
        )
          fail("UNSUPPORTED");
        const ids = new Set();
        const questions = qs.map((q) => {
          if (
            !safeText(q.id, 128) ||
            ids.has(q.id) ||
            !safeText(q.question, 4096)
          )
            fail("INVALID_ARGUMENT");
          ids.add(q.id);
          const options = q.options ?? [];
          if (
            !Array.isArray(options) ||
            options.length > 24 ||
            options.some((o) => !safeText(o.label, 512)) ||
            new Set(options.map((o) => o.label)).size !== options.length
          )
            fail("INVALID_ARGUMENT");
          return {
            id: q.id,
            question: q.question,
            options: options.map((o) => ({
              label: o.label,
              ...(safeText(o.description, 512)
                ? { description: o.description }
                : {}),
            })),
            multiSelect: q.multiSelect === true,
            ...(safeText(q.header, 256) ? { header: q.header } : {}),
          };
        });
        const id = randomUUID(),
          view = {
            questionId: id,
            runId: run,
            questions,
            status: "pending",
            expiresAt: Date.now() + 120000,
          };
        return new Promise((resolve, reject) => {
          const finish = (status, answers) => {
            if (!pending.delete(id)) return;
            clearTimeout(timer);
            req.signal?.removeEventListener("abort", abort);
            if (answers) resolve({ answers });
            else reject(new Error("User question " + status));
            send({ event: "question", run, question: { ...view, status } });
          };
          const abort = () => finish("withdrawn"),
            timer = setTimeout(() => finish("expired"), 120000);
          pending.set(id, { view, session, finish });
          req.signal?.addEventListener("abort", abort, { once: true });
          send({ event: "question", run, question: view });
        });
      });
    },
    withdraw(run) {
      for (const q of pending.values())
        if (!run || q.view.runId === run) q.finish("withdrawn");
    },
    handle(method, p) {
      if (method === "questions.list")
        return {
          items: [...pending.values()]
            .filter((q) => q.session === p.session)
            .map((q) => q.view),
        };
      const q = pending.get(p.id);
      if (
        !q ||
        q.session !== p.session ||
        q.view.runId !== active.get(p.session) ||
        Date.now() >= q.view.expiresAt
      )
        fail("NOT_FOUND");
      if (
        !Array.isArray(p.answers) ||
        p.answers.length !== q.view.questions.length
      )
        fail("INVALID_ARGUMENT");
      const answers = q.view.questions.map((item) => {
        const a = p.answers.find((x) => x?.id === item.id),
          labels = item.options.map((o) => o.label);
        if (
          !a ||
          !Array.isArray(a.selected) ||
          a.selected.length > labels.length ||
          new Set(a.selected).size !== a.selected.length ||
          a.selected.some((s) => !labels.includes(s)) ||
          (!item.multiSelect &&
            (a.selected.length > 1 || (a.selected.length && a.custom))) ||
          (a.custom !== undefined && !safeText(a.custom, 4096))
        )
          fail("INVALID_ARGUMENT");
        return {
          id: item.id,
          selected: a.selected,
          ...(a.custom ? { custom: a.custom } : {}),
        };
      });
      q.finish("answered", answers);
      return { questionId: p.id, status: "answered" };
    },
  };
}
