import { patch, post, put, request } from "./core";

/** Settings > Single sign-on (F64): the server's OIDC setup, read only, never the secret. */
export interface SsoSettings {
  status: "off" | "on" | "misconfigured";
  problem: string | null;
  issuer: string | null;
  client_id: string | null;
  label: string;
  required_groups: string[];
  password_login: string;
  redirect_uri: string | null;
  env: { name: string; value: string }[];
  bound: {
    user_id: string;
    username: string;
    role: string;
    disabled: boolean;
    last_login_at: string | null;
  }[];
}

export type AuthMode = "open" | "setup" | "login";

export interface User {
  user_id: string;
  username: string;
  role: Role;
  /** View people in AI usage (D242), effective: always true for an admin. */
  view_ai_people?: boolean;
}

/** Single sign-on, when the server has it turned on (ADR-0013). */
export interface SsoState {
  /** Button text, for example "Microsoft". */
  label: string;
  /** With SSO on, only administrators may use a password. */
  passwords_admins_only: boolean;
}

export interface AuthState {
  mode: AuthMode;
  user: User | null;
  csrf_token: string | null;
  sso?: SsoState | null;
}

export interface SignedIn {
  user: User;
  csrf_token?: string;
}

export type Role = "admin" | "analyst" | "auditor";

export interface ManagedUser {
  user_id: string;
  username: string;
  role: Role;
  disabled: boolean;
  pending: boolean;
  created_at: string;
  last_login_at: string | null;
  /** Signs in with single sign-on. */
  sso?: boolean;
  /** View people in AI usage (D242), effective: always true for an admin. */
  view_ai_people?: boolean;
}

/** A group suggested from template categories or vendors (SPEC 3.6). Never applied on its own. */
export interface GroupSuggestion {
  kind: "category" | "vendor";
  key: string;
  name: string;
  group_id: string | null;
  source_ids: string[];
  missing: string[];
}

export interface SourceGroup {
  group_id: string;
  name: string;
  description: string;
  source_ids: string[];
  user_ids: string[];
}

export interface ApiToken {
  token_id: string;
  label: string;
  created_at: string;
  expires_at: string;
  last_used_at: string | null;
}

export default {
  authState: () => request<AuthState>("/api/auth/state"),
  setup: (body: { token: string; username: string; password: string }) =>
    request<SignedIn>("/api/setup", post(body)),
  login: (body: { username: string; password: string }) =>
    request<SignedIn>("/api/auth/login", post(body)),
  logout: () => request<void>("/api/auth/logout", { method: "POST" }),
  /** Where to send the browser for single sign-on; a link token finishes an invite or reset. */
  startSso: (linkToken?: string) =>
    request<{ url: string }>(
      "/api/auth/sso/start",
      post(linkToken ? { link_token: linkToken } : {}),
    ),
  users: () => request<ManagedUser[]>("/api/users"),
  inviteUser: (body: { username: string; role: Role }) =>
    request<{ user: ManagedUser; invite_token: string }>("/api/users", post(body)),
  updateUser: (id: string, body: { role?: Role; disabled?: boolean; view_ai_people?: boolean }) =>
    request<ManagedUser>(`/api/users/${encodeURIComponent(id)}`, patch(body)),
  resetUser: (id: string) =>
    request<{ reset_token: string }>(`/api/users/${encodeURIComponent(id)}/reset`, {
      method: "POST",
    }),
  setPasswordFromLink: (body: { token: string; password: string }) =>
    request<void>("/api/account/password", post(body)),
  tokens: () => request<ApiToken[]>("/api/tokens"),
  createToken: (body: { label: string; days: number }) =>
    request<ApiToken & { token: string }>("/api/tokens", post(body)),
  revokeToken: (id: string) =>
    request<void>(`/api/tokens/${encodeURIComponent(id)}`, { method: "DELETE" }),
  signOutUser: (id: string) =>
    request<void>(`/api/users/${encodeURIComponent(id)}/signout`, { method: "POST" }),
  groups: () => request<SourceGroup[]>("/api/groups"),
  groupSuggestions: () => request<GroupSuggestion[]>("/api/groups/suggestions"),
  acceptGroupSuggestion: (body: {
    kind: GroupSuggestion["kind"];
    key: string;
    source_ids: string[];
  }) => request<SourceGroup>("/api/groups/suggestions/accept", post(body)),
  createGroup: (body: { name: string; description: string }) =>
    request<SourceGroup>("/api/groups", post(body)),
  deleteGroup: (id: string) =>
    request<void>(`/api/groups/${encodeURIComponent(id)}`, { method: "DELETE" }),
  setGroupSources: (id: string, sourceIds: string[]) =>
    request<SourceGroup>(
      `/api/groups/${encodeURIComponent(id)}/sources`,
      put({ source_ids: sourceIds }),
    ),
  setGroupMembers: (id: string, userIds: string[]) =>
    request<SourceGroup>(
      `/api/groups/${encodeURIComponent(id)}/members`,
      put({ user_ids: userIds }),
    ),
  ssoSettings: () => request<SsoSettings>("/api/settings/sso"),
  ssoTest: () => request<{ ok: boolean; message: string }>("/api/settings/sso/test", post({})),
};
