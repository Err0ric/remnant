// The API client, one module per area. Everything is imported from "@/lib/api"; `api` holds every
// area's calls, and no two areas have a call of the same name.
import ai from "./ai";
import alerts from "./alerts";
import ask from "./ask";
import auth from "./auth";
import dashboard from "./dashboard";
import detect from "./detect";
import install from "./install";
import live from "./live";
import people from "./people";
import reports from "./reports";
import search from "./search";
import sources from "./sources";
import templates from "./templates";

export {
  ApiError,
  endPageLoad,
  errorWords,
  list,
  setAuthLostHandler,
  setCsrfToken,
  setPageLoadWindow,
  startPageLoad,
  viewerZone,
} from "./core";
export * from "./ai";
export * from "./alerts";
export * from "./ask";
export * from "./auth";
export * from "./dashboard";
export * from "./detect";
export * from "./install";
export * from "./live";
export * from "./people";
export * from "./reports";
export * from "./search";
export * from "./sources";
export * from "./templates";

export const api = {
  ...ai,
  ...alerts,
  ...ask,
  ...auth,
  ...dashboard,
  ...detect,
  ...install,
  ...live,
  ...people,
  ...reports,
  ...search,
  ...sources,
  ...templates,
};
