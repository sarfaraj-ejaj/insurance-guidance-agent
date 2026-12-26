import { api, chatStream, publicChat } from "../../api/client.js";
import type { DocumentList } from "../../api/types.js";
import type { PageText } from "../../ui/citation/index.js";
import type { ChatDeps } from "./index.js";

/** The real wiring: the shared client. Views get this from the shell; tests pass fakes instead. */
export function defaultChatDeps(): ChatDeps {
  return {
    chatStream,
    publicChat,
    listDocuments: async (signal) => (await api<DocumentList>("GET", "/v1/documents", { signal })).documents,
    getPage: (id, page, signal) => api<PageText>("GET", `/v1/documents/${id}/pages/${page}`, { signal }),
  };
}
