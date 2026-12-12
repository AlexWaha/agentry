/** Route patterns by page id. The page ids are also the keys of docs-links.json. */
export const ROUTES = {
  overview: "/",
  needs: "/needs",
  board: "/board",
  tasks: "/tasks",
  task: "/tasks/$taskId",
  activity: "/activity",
  metrics: "/metrics",
  memory: "/memory",
  graphs: "/graphs",
  harness: "/harness",
} as const;

export type PageId = keyof typeof ROUTES;

export const PAGE_IDS = Object.keys(ROUTES) as PageId[];

/** Concrete paths for plain hrefs and navigation; the id is percent-encoded once. */
export const taskPath = (id: string): string => `/tasks/${encodeURIComponent(id)}`;
