import { httpRequest, request } from "@/lib/request";

export type AccountType = string;
export type AccountStatus = "正常" | "限流" | "异常" | "禁用";
export type ImageModel = string;
export type AuthRole = "admin" | "user";
export type ImageStorageMode = "local" | "webdav" | "both";

export type ImageStorageSettings = {
  enabled: boolean;
  mode: ImageStorageMode;
  webdav_url: string;
  webdav_username: string;
  webdav_password: string;
  webdav_root_path: string;
  public_base_url: string;
};

export type Account = {
  access_token: string;
  type: AccountType;
  source_type?: string | null;
  status: AccountStatus;
  quota: number;
  email?: string | null;
  user_id?: string | null;
  limits_progress?: Array<{
    feature_name?: string;
    remaining?: number;
    reset_after?: string;
  }>;
  default_model_slug?: string | null;
  restore_at?: string | null;
  success: number;
  fail: number;
  /** 当前图片在途数(正在生成、尚未结束的图片数)。号池空闲时持续 > 0 表示并发槽位泄漏。 */
  image_inflight?: number;
  last_used_at?: string | null;
  proxy?: string | null;
  last_relogin_at?: string | null;
  last_relogin_error?: string | null;
  relogin_fail_count?: number;
  relogin_paused?: boolean;
  has_auto_renewal?: boolean;
  has_plus_promo?: boolean;
  promo_title?: string | null;
  has_team_promo?: boolean;
  team_promo_title?: string | null;
  team_promo_campaign_id?: string | null;
  has_pro_lite_promo?: boolean;
  pro_lite_promo_title?: string | null;
  pro_lite_promo_campaign_id?: string | null;
  promo_campaigns?: PromoCampaign[];
  promo_checked_at?: string | null;
  chat_test_status?: "未测试" | "可用" | "不可用" | "测试失败";
  chat_test_checked_at?: string | null;
  chat_test_error?: string | null;
  real_chat_test_status?: "未测试" | "可用" | "不可用" | "测试失败";
  real_chat_test_checked_at?: string | null;
  real_chat_test_error?: string | null;
  real_chat_test_prompt?: string | null;
  real_chat_test_conversation_url?: string | null;
  created_at?: string | null;
  access_token_expires_at?: string | null;
  auth_session_expires_at?: string | null;
  last_token_refresh_at?: string | null;
};

export type AccountImportPayload = {
  access_token: string;
  accessToken?: string;
  type?: string;
  export_type?: string;
  source_type?: string;
  [key: string]: unknown;
};

export type Model = {
  id: string;
  object: string;
  created: number;
  owned_by: string;
  permission: unknown[];
  root: string;
  parent: string | null;
};

type AccountListResponse = {
  items: Account[];
};

type ModelListResponse = {
  object: string;
  data: Model[];
};

type AccountMutationResponse = {
  items: Account[];
  added?: number;
  skipped?: number;
  merged?: number;
  removed?: number;
  refreshed?: number;
  relogined?: number;
  errors?: Array<{ access_token: string; error: string }>;
};

export type AccountRefreshResponse = {
  items: Account[];
  refreshed: number;
  relogined?: number;
  errors: Array<{ access_token: string; error: string }>;
};

export type RefreshProgressResponse = {
  total: number;
  processed: number;
  done: boolean;
  error: string | null;
  status_counts?: Record<string, number>;
  total_quota?: number;
  result?: AccountRefreshResponse | null;
  results?: Array<{ token: string; status: string; error?: string | null }>;
};

type AccountUpdateResponse = {
  item: Account;
  items: Account[];
};

export interface PromoCouponSlug {
  slug: string;
  label: string;
  enabled: boolean;
}

export type PromoCampaign = {
  key: string;
  category: "plus" | "team" | "pro_lite" | "pro" | "go" | "other" | string;
  id: string;
  plan_name: string;
  title: string;
  summary?: string;
  promotion_type_label?: string;
  discount_percentage?: number | null;
  duration_num_periods?: number | null;
  duration_period?: string;
  expires_at?: string | null;
  source?: string;
  discount_amount?: number | null;
  discount_currency?: string | null;
  credit_grant?: unknown;
};

export type PlusTrialEligibilityResult = {
  access_token: string;
  eligible: boolean | null;
  plus_eligible?: boolean | null;
  promo_title: string;
  team_eligible?: boolean | null;
  team_promo_title?: string;
  team_promo_campaign_id?: string;
  pro_lite_eligible?: boolean | null;
  pro_lite_promo_title?: string;
  pro_lite_promo_campaign_id?: string;
  promo_campaigns?: PromoCampaign[];
  checked_at: string | null;
  error: string | null;
};

export type TeamTrialCheckoutResponse = {
  access_token: string;
  url: string;
  checkout_session_id: string;
  country: string;
  currency: string;
  promo_campaign_id: string;
};

type PlusTrialEligibilityResponse = {
  results: PlusTrialEligibilityResult[];
  items: Account[];
};

export type ChatUsabilityResult = {
  access_token: string;
  usable: boolean | null;
  status: "未测试" | "可用" | "不可用" | "测试失败";
  checked_at: string | null;
  error: string | null;
};

type ChatUsabilityResponse = {
  results: ChatUsabilityResult[];
  items: Account[];
};

export type RealChatTestResult = {
  access_token: string;
  usable: boolean | null;
  status: "未测试" | "可用" | "不可用" | "测试失败";
  checked_at: string | null;
  error: string | null;
  prompt_id: string | null;
  prompt: string | null;
  conversation_id: string | null;
  conversation_url: string | null;
};

type RealChatTestResponse = {
  results: RealChatTestResult[];
  items: Account[];
};

export type ProxyRuntimeEgressMode = "direct" | "single_proxy";
export type ProxyRuntimeClearanceMode = "none" | "manual" | "flaresolverr";

export type ProxyRuntimeClearanceSettings = {
  enabled: boolean;
  mode: ProxyRuntimeClearanceMode;
  cf_cookies: string;
  cf_clearance: string;
  user_agent: string;
  browser: string;
  flaresolverr_url: string;
  timeout_sec: number | string;
  refresh_interval: number | string;
  warm_up_on_start: boolean;
  has_cf_cookies?: boolean;
  has_cf_clearance?: boolean;
};

export type ProxyRuntimeSettings = {
  enabled: boolean;
  egress_mode: ProxyRuntimeEgressMode;
  proxy_url: string;
  resource_proxy_url: string;
  skip_ssl_verify: boolean;
  reset_session_status_codes: number[];
  clearance: ProxyRuntimeClearanceSettings;
};

export type ProxyRuntimeStatus = {
  enabled: boolean;
  egress_mode: ProxyRuntimeEgressMode | string;
  proxy_source: string;
  has_proxy: boolean;
  clearance_enabled: boolean;
  clearance_mode: ProxyRuntimeClearanceMode | string;
  has_clearance_bundle: boolean;
  cached_clearance_hosts: string[];
};

export type ProxyRuntimeResponse = {
  runtime: ProxyRuntimeSettings;
  status: ProxyRuntimeStatus;
};

export type ThirdPartyAppsSettings = {
  infinite_canvas: {
    enabled: boolean;
    url: string;
  };
};

export type SettingsConfig = {
  proxy: string;
  base_url?: string;
  global_system_prompt?: string;
  default_upstream_model_name?: string;
  default_thinking_effort?: "auto" | "standard" | "extended" | "max";
  sensitive_words?: string[];
  ai_review?: {
    enabled?: boolean;
    base_url?: string;
    api_key?: string;
    model?: string;
    prompt?: string;
  };
  refresh_account_interval_minute?: number | string;
  image_retention_hours?: number | string;
  image_poll_timeout_secs?: number | string;
  image_account_concurrency?: number | string;
  image_parallel_generation?: boolean;
  image_settle_enabled?: boolean;
  image_check_before_hit_enabled?: boolean;
  image_remove_conversation_after_result?: boolean;
  image_remove_conversation_always?: boolean;
  image_settle_secs?: number | string;
  image_timeout_retry_secs?: number | string;
  auto_remove_invalid_accounts?: boolean;
  auto_remove_rate_limited_accounts?: boolean;
  auto_relogin_after_refresh?: boolean;
  log_levels?: string[];
  image_storage?: ImageStorageSettings;
  proxy_runtime?: ProxyRuntimeSettings;
  third_party_apps?: ThirdPartyAppsSettings;
  backup?: BackupSettings;
  backup_state?: BackupState;
  [key: string]: unknown;
};

export type BackupInclude = {
  config: boolean;
  cpa: boolean;
  sub2api: boolean;
  logs: boolean;
  image_tasks: boolean;
  accounts_snapshot: boolean;
  auth_keys_snapshot: boolean;
  images: boolean;
};

export type BackupSettings = {
  enabled: boolean;
  provider: "cloudflare_r2" | string;
  account_id: string;
  access_key_id: string;
  secret_access_key: string;
  bucket: string;
  prefix: string;
  interval_minutes: number | string;
  rotation_keep: number | string;
  encrypt: boolean;
  passphrase: string;
  include: BackupInclude;
};

export type BackupState = {
  running: boolean;
  last_started_at?: string | null;
  last_finished_at?: string | null;
  last_status?: string;
  last_error?: string | null;
  last_object_key?: string | null;
};

export type BackupItem = {
  key: string;
  name: string;
  size: number;
  updated_at?: string | null;
  encrypted: boolean;
};

export type BackupDetail = {
  key: string;
  name: string;
  encrypted: boolean;
  created_at?: string | null;
  trigger?: string | null;
  app_version?: string | null;
  storage_backend?: Record<string, unknown> | null;
  files: Array<{
    name: string;
    exists: boolean;
    content_type?: string;
    size: number;
    sha256?: string;
  }>;
  snapshots: Array<{
    name: string;
    count: number;
  }>;
};

export type ManagedImage = {
  rel: string;
  path?: string;
  name: string;
  date: string;
  size: number;
  url: string;
  thumbnail_url?: string;
  created_at: string;
  width?: number;
  height?: number;
  tags?: string[];
};

export type SystemLog = {
  id: string;
  time: string;
  type: "call" | "account" | string;
  summary?: string;
  detail?: Record<string, unknown>;
  [key: string]: unknown;
};

export type ImageResponse = {
  created: number;
  data: Array<{ b64_json?: string; url?: string; revised_prompt?: string }>;
};

export type ImageTask = {
  id: string;
  status: "queued" | "running" | "success" | "error";
  mode: "generate" | "edit";
  model?: ImageModel;
  size?: string;
  quality?: string;
  created_at: string;
  updated_at: string;
  conversation_id?: string;
  data?: Array<{ b64_json?: string; url?: string; revised_prompt?: string }>;
  error?: string;
  progress?: string;
  elapsed_secs?: number;
  duration_ms?: number;
};

type ImageTaskListResponse = {
  items: ImageTask[];
  missing_ids: string[];
};

export type LoginResponse = {
  ok: boolean;
  version: string;
  role: AuthRole;
  subject_id: string;
  name: string;
};

export type UserKey = {
  id: string;
  name: string;
  role: "user";
  enabled: boolean;
  created_at: string | null;
  last_used_at: string | null;
  /** Empty = the key may use every exposed model. */
  allowed_models: string[];
};

export async function login(authKey: string) {
  const normalizedAuthKey = String(authKey || "").trim();
  return httpRequest<LoginResponse>("/auth/login", {
    method: "POST",
    body: {},
    headers: {
      Authorization: `Bearer ${normalizedAuthKey}`,
    },
    redirectOnUnauthorized: false,
  });
}

export async function fetchAccounts() {
  return httpRequest<AccountListResponse>("/api/accounts");
}

export async function checkPlusTrialEligibility(accessTokens: string[]) {
  return httpRequest<PlusTrialEligibilityResponse>("/api/accounts/plus-trial-eligibility", {
    method: "POST",
    body: { access_tokens: accessTokens },
  });
}

export async function createTeamTrialCheckout(payload: {
  access_token: string;
  workspace_name?: string;
  seat_quantity?: number;
  currency?: string;
}) {
  return httpRequest<TeamTrialCheckoutResponse>("/api/accounts/team-trial-checkout", {
    method: "POST",
    body: payload,
  });
}

export async function testChatUsability(accessTokens: string[]) {
  return httpRequest<ChatUsabilityResponse>("/api/accounts/chat-usability", {
    method: "POST",
    body: { access_tokens: accessTokens },
  });
}

export async function testRealChat(accessTokens: string[]) {
  return httpRequest<RealChatTestResponse>("/api/accounts/real-chat-test", {
    method: "POST",
    body: { access_tokens: accessTokens },
  });
}

export async function fetchModels() {
  return httpRequest<ModelListResponse>("/v1/models");
}

export async function createAccounts(tokens: string[], accounts: AccountImportPayload[] = []) {
  return httpRequest<AccountMutationResponse>("/api/accounts", {
    method: "POST",
    body: { tokens, accounts },
  });
}

export type OAuthLoginStartResponse = {
  session_id: string;
  authorize_url: string;
  expires_in: string;
  redirect_uri_prefix: string;
};

export async function startOAuthLogin(emailHint?: string) {
  return httpRequest<OAuthLoginStartResponse>("/api/accounts/oauth/start", {
    method: "POST",
    body: { email_hint: emailHint ?? "" },
  });
}

export async function finishOAuthLogin(sessionId: string, callback: string) {
  return httpRequest<AccountMutationResponse>("/api/accounts/oauth/finish", {
    method: "POST",
    body: { session_id: sessionId, callback },
  });
}

export async function deleteAccounts(tokens: string[]) {
  return httpRequest<AccountMutationResponse>("/api/accounts", {
    method: "DELETE",
    body: { tokens },
  });
}

export async function refreshAccounts(accessTokens: string[]) {
  return httpRequest<{ progress_id: string }>("/api/accounts/refresh", {
    method: "POST",
    body: { access_tokens: accessTokens },
  });
}

export async function fetchRefreshProgress(progressId: string) {
  return httpRequest<RefreshProgressResponse>(`/api/accounts/refresh/progress/${progressId}`);
}

export async function reLoginAccounts(accessTokens: string[]) {
  return httpRequest<{ progress_id: string }>("/api/accounts/re-login", {
    method: "POST",
    body: { access_tokens: accessTokens },
  });
}

export async function fetchReLoginProgress(progressId: string) {
  return httpRequest<RefreshProgressResponse>(`/api/accounts/re-login/progress/${progressId}`);
}

export async function updateAccount(
  accessToken: string,
  updates: {
    type?: AccountType;
    status?: AccountStatus;
    quota?: number;
    proxy?: string;
  },
) {
  return httpRequest<AccountUpdateResponse>("/api/accounts/update", {
    method: "POST",
    body: {
      access_token: accessToken,
      ...updates,
    },
  });
}

export async function generateImage(prompt: string, model?: ImageModel, size?: string, quality = "auto") {
  return httpRequest<ImageResponse>(
    "/v1/images/generations",
    {
      method: "POST",
      body: {
        prompt,
        ...(model ? { model } : {}),
        ...(size ? { size } : {}),
        quality,
        n: 1,
        response_format: "b64_json",
      },
    },
  );
}

export async function editImage(files: File | File[], prompt: string, model?: ImageModel, size?: string, quality = "auto") {
  const formData = new FormData();
  const uploadFiles = Array.isArray(files) ? files : [files];

  uploadFiles.forEach((file) => {
    formData.append("image", file);
  });
  formData.append("prompt", prompt);
  if (model) {
    formData.append("model", model);
  }
  if (size) {
    formData.append("size", size);
  }
  formData.append("quality", quality);
  formData.append("n", "1");

  return httpRequest<ImageResponse>(
    "/v1/images/edits",
    {
      method: "POST",
      body: formData,
    },
  );
}

export async function createImageGenerationTask(clientTaskId: string, prompt: string, model?: ImageModel, size?: string, quality = "auto") {
  return httpRequest<ImageTask>("/api/image-tasks/generations", {
    method: "POST",
    body: {
      client_task_id: clientTaskId,
      prompt,
      ...(model ? { model } : {}),
      ...(size ? { size } : {}),
      quality,
    },
  });
}

export async function createImageEditTask(
  clientTaskId: string,
  files: File | File[],
  prompt: string,
  model?: ImageModel,
  size?: string,
  quality = "auto",
) {
  const formData = new FormData();
  const uploadFiles = Array.isArray(files) ? files : [files];

  uploadFiles.forEach((file) => {
    formData.append("image", file);
  });
  formData.append("client_task_id", clientTaskId);
  formData.append("prompt", prompt);
  if (model) {
    formData.append("model", model);
  }
  if (size) {
    formData.append("size", size);
  }
  formData.append("quality", quality);

  return httpRequest<ImageTask>("/api/image-tasks/edits", {
    method: "POST",
    body: formData,
  });
}

export async function fetchImageTasks(ids: string[]) {
  const params = new URLSearchParams();
  if (ids.length > 0) {
    params.set("ids", ids.join(","));
  }
  params.set("_t", String(Date.now()));
  return httpRequest<ImageTaskListResponse>(`/api/image-tasks?${params.toString()}`);
}

export async function resumeImagePoll(taskId: string, extraTimeoutSecs = 30) {
  return httpRequest<ImageTask>(`/api/image-tasks/${encodeURIComponent(taskId)}/resume-poll`, {
    method: "POST",
    body: { extra_timeout_secs: extraTimeoutSecs },
  });
}

export async function fetchSettingsConfig() {
  return httpRequest<{ config: SettingsConfig }>("/api/settings");
}

export async function updateSettingsConfig(settings: SettingsConfig) {
  return httpRequest<{ config: SettingsConfig }>("/api/settings", {
    method: "POST",
    body: settings,
  });
}

export async function fetchThirdPartyApps() {
  return httpRequest<{ third_party_apps: ThirdPartyAppsSettings }>("/api/third-party-apps");
}

export async function testBackupConnection() {
  return httpRequest<{ result: { ok: boolean; status: number } }>("/api/backup/test", {
    method: "POST",
    body: {},
  });
}

export async function testImageStorageConnection() {
  return httpRequest<{ result: { ok: boolean; status: number; error?: string } }>("/api/image-storage/test", {
    method: "POST",
    body: {},
  });
}

export async function syncImageStorage() {
  return httpRequest<{ result: { uploaded: number; skipped: number; failed: number } }>("/api/image-storage/sync", {
    method: "POST",
    body: {},
  });
}

export async function fetchBackups() {
  return httpRequest<{ items: BackupItem[]; state: BackupState; settings: BackupSettings }>("/api/backups");
}

export async function runBackupNow() {
  return httpRequest<{ result: { key: string; size: number; encrypted: boolean } }>("/api/backups/run", {
    method: "POST",
    body: {},
  });
}

export async function deleteBackup(key: string) {
  return httpRequest<{ ok: boolean }>("/api/backups/delete", {
    method: "POST",
    body: { key },
  });
}

export async function fetchBackupDetail(key: string) {
  const params = new URLSearchParams();
  params.set("key", key);
  return httpRequest<{ item: BackupDetail }>(`/api/backups/detail?${params.toString()}`);
}

export function getBackupDownloadUrl(key: string) {
  const params = new URLSearchParams();
  params.set("key", key);
  return `/api/backups/download?${params.toString()}`;
}

export async function fetchManagedImages(filters: { start_date?: string; end_date?: string }) {
  const params = new URLSearchParams();
  if (filters.start_date) params.set("start_date", filters.start_date);
  if (filters.end_date) params.set("end_date", filters.end_date);
  return httpRequest<{ items: ManagedImage[]; groups: Array<{ date: string; items: ManagedImage[] }> }>(
    `/api/images${params.toString() ? `?${params.toString()}` : ""}`,
  );
}

export async function deleteManagedImages(body: { paths?: string[]; start_date?: string; end_date?: string; all_matching?: boolean }) {
  return httpRequest<{ removed: number }>("/api/images/delete", { method: "POST", body });
}

export async function downloadImages(paths: string[]) {
  const response = await request.post("/api/images/download", { paths }, { responseType: "blob" });
  const blob = response.data as Blob;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "images.zip";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export async function downloadSingleImage(path: string) {
  const response = await request.get(`/api/images/download/${path}`, { responseType: "blob" });
  const blob = response.data as Blob;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = path.split("/").pop() || "image.png";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export async function fetchImageTags() {
  return httpRequest<{ tags: string[] }>("/api/images/tags");
}

export async function setImageTags(path: string, tags: string[]) {
  return httpRequest<{ ok: boolean; tags: string[] }>("/api/images/tags", {
    method: "POST",
    body: { path, tags },
  });
}

export async function deleteImageTag(tag: string) {
  return httpRequest<{ ok: boolean; removed_from: number }>(`/api/images/tags/${encodeURIComponent(tag)}`, {
    method: "DELETE",
  });
}

export type ImageStorageStats = {
  disk_total_mb: number; disk_used_mb: number; disk_free_mb: number;
  image_count: number; image_size_mb: number; image_size_bytes: number;
};

export async function fetchImageStorage() {
  return httpRequest<ImageStorageStats>("/api/images/storage");
}

export async function compressAllImages() {
  return httpRequest<{ compressed: number; saved_bytes: number; saved_mb: number }>("/api/images/storage/compress", { method: "POST" });
}

export async function deleteToTarget(targetFreeMb: number) {
  return httpRequest<{ removed: number; freed_mb: number; done: boolean }>(
    `/api/images/storage/cleanup-to-target?target_free_mb=${targetFreeMb}&dry_run=false`,
    { method: "POST" },
  );
}

export async function fetchSystemLogs(filters: { type?: string; start_date?: string; end_date?: string }) {
  const params = new URLSearchParams();
  if (filters.type) params.set("type", filters.type);
  if (filters.start_date) params.set("start_date", filters.start_date);
  if (filters.end_date) params.set("end_date", filters.end_date);
  return httpRequest<{ items: SystemLog[] }>(`/api/logs${params.toString() ? `?${params.toString()}` : ""}`);
}

export async function deleteSystemLogs(ids: string[]) {
  return httpRequest<{ removed: number }>("/api/logs/delete", {
    method: "POST",
    body: { ids },
  });
}

export async function fetchUserKeys() {
  return httpRequest<{ items: UserKey[] }>("/api/auth/users");
}

export async function createUserKey(name: string, allowedModels: string[] = []) {
  return httpRequest<{ item: UserKey; key: string; items: UserKey[] }>("/api/auth/users", {
    method: "POST",
    body: { name, allowed_models: allowedModels },
  });
}

export async function updateUserKey(
  keyId: string,
  updates: { enabled?: boolean; name?: string; key?: string; allowed_models?: string[] },
) {
  return httpRequest<{ item: UserKey; items: UserKey[] }>(`/api/auth/users/${keyId}`, {
    method: "POST",
    body: updates,
  });
}

export async function deleteUserKey(keyId: string) {
  return httpRequest<{ items: UserKey[] }>(`/api/auth/users/${keyId}`, {
    method: "DELETE",
  });
}

// ── CPA (CLIProxyAPI) ──────────────────────────────────────────────

export type CPAPool = {
  id: string;
  name: string;
  base_url: string;
  import_job?: CPAImportJob | null;
};

export type CPARemoteFile = {
  name: string;
  email: string;
};

export type CPAImportJob = {
  job_id: string;
  status: "pending" | "running" | "completed" | "failed";
  created_at: string;
  updated_at: string;
  total: number;
  completed: number;
  added: number;
  skipped: number;
  refreshed: number;
  failed: number;
  errors: Array<{ name: string; error: string }>;
};

export async function fetchCPAPools() {
  return httpRequest<{ pools: CPAPool[] }>("/api/cpa/pools");
}

export async function createCPAPool(pool: { name: string; base_url: string; secret_key: string }) {
  return httpRequest<{ pool: CPAPool; pools: CPAPool[] }>("/api/cpa/pools", {
    method: "POST",
    body: pool,
  });
}

export async function updateCPAPool(
  poolId: string,
  updates: { name?: string; base_url?: string; secret_key?: string },
) {
  return httpRequest<{ pool: CPAPool; pools: CPAPool[] }>(`/api/cpa/pools/${poolId}`, {
    method: "POST",
    body: updates,
  });
}

export async function deleteCPAPool(poolId: string) {
  return httpRequest<{ pools: CPAPool[] }>(`/api/cpa/pools/${poolId}`, {
    method: "DELETE",
  });
}

export async function fetchCPAPoolFiles(poolId: string) {
  return httpRequest<{ pool_id: string; files: CPARemoteFile[] }>(`/api/cpa/pools/${poolId}/files`);
}

export async function startCPAImport(poolId: string, names: string[]) {
  return httpRequest<{ import_job: CPAImportJob | null }>(`/api/cpa/pools/${poolId}/import`, {
    method: "POST",
    body: { names },
  });
}

export async function fetchCPAPoolImportJob(poolId: string) {
  return httpRequest<{ import_job: CPAImportJob | null }>(`/api/cpa/pools/${poolId}/import`);
}

// ── Sub2API ────────────────────────────────────────────────────────

export type Sub2APIServer = {
  id: string;
  name: string;
  base_url: string;
  email: string;
  has_api_key: boolean;
  group_id: string;
  import_job?: CPAImportJob | null;
};

export type Sub2APIRemoteAccount = {
  id: string;
  name: string;
  email: string;
  plan_type: string;
  status: string;
  expires_at: string;
  has_refresh_token: boolean;
};

export type Sub2APIRemoteGroup = {
  id: string;
  name: string;
  description: string;
  platform: string;
  status: string;
  account_count: number;
  active_account_count: number;
};

export async function fetchSub2APIServers() {
  return httpRequest<{ servers: Sub2APIServer[] }>("/api/sub2api/servers");
}

export async function createSub2APIServer(server: {
  name: string;
  base_url: string;
  email: string;
  password: string;
  api_key: string;
  group_id: string;
}) {
  return httpRequest<{ server: Sub2APIServer; servers: Sub2APIServer[] }>("/api/sub2api/servers", {
    method: "POST",
    body: server,
  });
}

export async function updateSub2APIServer(
  serverId: string,
  updates: {
    name?: string;
    base_url?: string;
    email?: string;
    password?: string;
    api_key?: string;
    group_id?: string;
  },
) {
  return httpRequest<{ server: Sub2APIServer; servers: Sub2APIServer[] }>(`/api/sub2api/servers/${serverId}`, {
    method: "POST",
    body: updates,
  });
}

export async function fetchSub2APIServerGroups(serverId: string) {
  return httpRequest<{ server_id: string; groups: Sub2APIRemoteGroup[] }>(
    `/api/sub2api/servers/${serverId}/groups`,
  );
}

export async function deleteSub2APIServer(serverId: string) {
  return httpRequest<{ servers: Sub2APIServer[] }>(`/api/sub2api/servers/${serverId}`, {
    method: "DELETE",
  });
}

export async function fetchSub2APIServerAccounts(serverId: string) {
  return httpRequest<{ server_id: string; accounts: Sub2APIRemoteAccount[] }>(
    `/api/sub2api/servers/${serverId}/accounts`,
  );
}

export async function startSub2APIImport(serverId: string, accountIds: string[]) {
  return httpRequest<{ import_job: CPAImportJob | null }>(`/api/sub2api/servers/${serverId}/import`, {
    method: "POST",
    body: { account_ids: accountIds },
  });
}

export async function fetchSub2APIImportJob(serverId: string) {
  return httpRequest<{ import_job: CPAImportJob | null }>(`/api/sub2api/servers/${serverId}/import`);
}

// ── Upstream proxy ────────────────────────────────────────────────

export type ProxySettings = {
  enabled: boolean;
  url: string;
};

export type ProxyTestResult = {
  ok: boolean;
  status: number;
  latency_ms: number;
  error: string | null;
  proxy_source?: string;
  has_proxy?: boolean;
};

export type ClearanceTestResult = {
  ok: boolean;
  status: string;
  latency_ms: number;
  has_cookies: boolean;
  user_agent: string;
  error: string | null;
  runtime: ProxyRuntimeStatus;
};

export async function fetchProxy() {
  return httpRequest<{ proxy: ProxySettings }>("/api/proxy");
}

export async function updateProxy(updates: { enabled?: boolean; url?: string }) {
  return httpRequest<{ proxy: ProxySettings }>("/api/proxy", {
    method: "POST",
    body: updates,
  });
}

export async function testProxy(url?: string) {
  return httpRequest<{ result: ProxyTestResult }>("/api/proxy/test", {
    method: "POST",
    body: { url: url ?? "" },
  });
}

export async function fetchProxyRuntime() {
  return httpRequest<ProxyRuntimeResponse>("/api/proxy/runtime");
}

export async function updateProxyRuntime(runtime: ProxyRuntimeSettings) {
  return httpRequest<ProxyRuntimeResponse>("/api/proxy/runtime", {
    method: "POST",
    body: runtime,
  });
}

export async function testProxyClearance(targetUrl?: string) {
  return httpRequest<{ result: ClearanceTestResult }>("/api/proxy/clearance/test", {
    method: "POST",
    body: { target_url: targetUrl ?? "https://chatgpt.com" },
  });
}

// ── Keeper: mailbox routing / patrol / password import ─────────────

export type MailboxKind = "cloudflare_temp_email" | "gmail_api" | "imap";

/** 保存在后端的单个邮箱配置；密钥字段回读时为空字符串，并附带 has_<字段>。 */
export type MailboxProviderSettings = {
  kind: MailboxKind;
  require_recipient_match?: boolean;
  [key: string]: unknown;
};

export type MailboxRoute = {
  match: string;
  provider: string;
  allow_register?: boolean;
};

export type MailboxSettings = {
  providers: Record<string, MailboxProviderSettings>;
  routes: MailboxRoute[];
  otp_timeout_seconds: number;
  poll_interval_seconds: number;
  /** true while mailboxes still come from MAILBOX_* env; the first save from the page takes them over. */
  env_pending?: boolean;
};

export type MailboxTestResult = {
  ok: boolean;
  error?: string;
  [key: string]: unknown;
};

export type MailboxResolveResult = {
  email: string;
  mailbox: string | null;
  kind?: string | null;
  error?: string;
};

export async function fetchMailboxSettings() {
  return httpRequest<MailboxSettings>("/api/keeper/mailboxes");
}

export async function saveMailboxSettings(settings: MailboxSettings) {
  return httpRequest<MailboxSettings>("/api/keeper/mailboxes", {
    method: "POST",
    body: settings,
  });
}

export async function testMailbox(name: string) {
  return httpRequest<MailboxTestResult>(`/api/keeper/mailboxes/${encodeURIComponent(name)}/test`, {
    method: "POST",
  });
}

export async function resolveMailbox(email: string) {
  return httpRequest<MailboxResolveResult>("/api/keeper/mailboxes/resolve", {
    method: "POST",
    body: { email },
  });
}

export type KeeperSettings = {
  patrol_enabled: boolean;
  patrol_time: string;
  patrol_check_trials: boolean;
  promo_coupon_probe_enabled: boolean;
  promo_coupon_slugs: PromoCouponSlug[];
  auto_relogin_enabled: boolean;
  relogin_without_password: boolean;
  relogin_cooldown_hours: number;
  push_auth_wait_seconds: number;
  relogin_max_failures: number;
  relogin_delay_min_seconds: number;
  relogin_delay_max_seconds: number;
  relogin_when_access_token_expires_within_hours: number;
  keep_runs: number;
  auto_register_enabled: boolean;
  auto_register_time: string;
  auto_register_domain: string;
  auto_register_prefix: string;
  auto_register_daily_count: number;
  auto_register_interval_minutes: number;
  auto_register_max_normal_accounts: number;
};

export type KeeperSettingsResponse = KeeperSettings & {
  next_run_at: string;
  next_register_at?: string;
};

export type PatrolResult = "ok" | "relogged_in" | "relogin_failed" | "needs_manual" | "skipped" | "error";

export type PatrolRun = {
  id: string;
  trigger: string;
  state: "running" | "finished" | "failed";
  started_at: string;
  finished_at: string | null;
  total: number;
  done: number;
  counts: Partial<Record<PatrolResult, number>>;
  error?: string;
};

export type PatrolEntry = {
  at: string;
  email?: string;
  token: string;
  status_before?: string | null;
  status_after?: string | null;
  actions?: Array<"refresh" | "relogin" | "trial_check" | string>;
  result: PatrolResult;
  error?: string;
  refresh_error?: string;
  has_refresh_token?: boolean;
  has_password?: boolean;
  promo_found?: string[];
  trial_check_error?: string;
};

export type PatrolRunDetail = PatrolRun & {
  entries: PatrolEntry[];
};

export async function fetchKeeperSettings() {
  return httpRequest<KeeperSettingsResponse>("/api/keeper/settings");
}

export async function saveKeeperSettings(settings: Partial<KeeperSettings>) {
  return httpRequest<KeeperSettingsResponse>("/api/keeper/settings", {
    method: "POST",
    body: settings,
  });
}

export type DailyChatSettings = {
  enabled: boolean;
  window_start: string;
  window_end: string;
  min_gap_minutes: number;
  include_limited: boolean;
  keep_days: number;
};

export type DailyChatItemState = "pending" | "running" | "done" | "skipped";

export type DailyChatItem = {
  id: string;
  key: string;
  email: string;
  label: string;
  scheduled_at: string | null;
  planned_at: string | null;
  state: DailyChatItemState;
  rescheduled?: boolean;
  skip_kind?: "ineligible" | "window" | "interrupted";
  reason?: string;
  trigger?: "schedule" | "manual";
  started_at?: string;
  finished_at?: string;
  duration_seconds?: number;
  result?: string;
  error?: string;
  prompt?: string;
  prompt_id?: string;
  conversation_url?: string;
};

export type DailyChatPlan = {
  date: string;
  created_at?: string;
  rescheduled_at?: string;
  window?: string;
  min_gap_minutes?: number;
  items: DailyChatItem[];
  counts?: Record<string, number>;
};

export type DailyChatOverview = {
  settings: DailyChatSettings;
  today: DailyChatPlan | null;
  counts: Record<string, number>;
  next_item_at: string | null;
  days: { date: string; counts: Record<string, number> }[];
};

export async function fetchDailyChat() {
  return httpRequest<DailyChatOverview>("/api/daily-chat");
}

export async function saveDailyChatSettings(settings: Partial<DailyChatSettings>) {
  return httpRequest<DailyChatOverview>("/api/daily-chat/settings", {
    method: "POST",
    body: settings,
  });
}

export async function rescheduleDailyChat() {
  return httpRequest<DailyChatOverview>("/api/daily-chat/reschedule", { method: "POST" });
}

export async function runDailyChatItem(itemId: string) {
  return httpRequest<{ item: DailyChatItem }>(`/api/daily-chat/items/${encodeURIComponent(itemId)}/run`, { method: "POST" });
}

export async function fetchDailyChatDay(day: string) {
  return httpRequest<DailyChatPlan>(`/api/daily-chat/days/${encodeURIComponent(day)}`);
}

export async function runPatrolNow() {
  return httpRequest<Partial<PatrolRun> & { state: string }>("/api/keeper/patrol/run", {
    method: "POST",
  });
}

export async function fetchPatrolRuns() {
  return httpRequest<{ items: PatrolRun[] }>("/api/keeper/patrol/runs");
}

export async function fetchPatrolRun(runId: string) {
  return httpRequest<PatrolRunDetail>(`/api/keeper/patrol/runs/${encodeURIComponent(runId)}`);
}

export type PasswordImportItem = {
  ok: boolean;
  email: string;
  error?: string | null;
  added?: boolean;
  updated?: boolean;
  skipped?: boolean;
  detail?: string;
};

export type PasswordImportJob = {
  id: string;
  state: "running" | "finished";
  total: number;
  done: number;
  items: PasswordImportItem[];
};

export async function startPasswordImport(text: string) {
  return httpRequest<PasswordImportJob>("/api/keeper/import-passwords", {
    method: "POST",
    body: { text },
  });
}

export type RegisterOutcome = "registered" | "existing_added" | "skipped" | "failed";

export type RegisterRun = {
  id: string;
  trigger: string;
  state: "running" | "finished" | "failed";
  started_at: string;
  finished_at: string | null;
  total: number;
  done: number;
  counts: Partial<Record<RegisterOutcome, number>>;
  domain?: string;
  interval_minutes?: number;
  emails?: string[];
  current_email?: string | null;
  next_attempt_at?: string | null;
  skip_reason?: string;
  stopped_reason?: string;
  error?: string;
};

export type RegisterEntry = {
  at: string;
  email: string;
  ok: boolean;
  registered: boolean;
  outcome: RegisterOutcome;
  error?: string;
  detail?: string;
};

export type RegisterRunDetail = RegisterRun & {
  entries: RegisterEntry[];
};

export type ManualRegisterOptions = {
  domain?: string;
  prefix?: string;
  count?: number;
  interval_minutes?: number;
  emails?: string[] | string;
};

export async function runAutoRegisterNow(options?: ManualRegisterOptions) {
  return httpRequest<Partial<RegisterRun> & { state: string }>("/api/keeper/register/run", {
    method: "POST",
    ...(options ? { body: options } : {}),
  });
}

export async function stopAutoRegister() {
  return httpRequest<{ stopped: boolean; running: boolean; id?: string }>("/api/keeper/register/stop", {
    method: "POST",
  });
}

export async function fetchRegisterRuns() {
  return httpRequest<{ items: RegisterRun[] }>("/api/keeper/register/runs");
}

export async function fetchRegisterRun(runId: string) {
  return httpRequest<RegisterRunDetail>(`/api/keeper/register/runs/${encodeURIComponent(runId)}`);
}

export async function fetchLatestKeeperJob() {
  return httpRequest<{ job: PasswordImportJob | null }>("/api/keeper/jobs/latest");
}

export async function fetchKeeperJob(jobId: string) {
  return httpRequest<PasswordImportJob>(`/api/keeper/jobs/${encodeURIComponent(jobId)}`);
}

// ── Model management ───────────────────────────────────────────────

export type ModelResult = "exposed" | "hidden" | "no_account";

export type ModelAccessWarning = {
  account_type: string;
  model: string;
  status: number;
  at: string;
  detail: string;
};

export type CatalogModel = {
  id: string;
  title: string;
  reasoning_type: string;
  tags: string[];
  /** Account types whose model list contains this model. */
  available_types: string[];
  anonymous: boolean;
  exposed: boolean;
  /** Account types the rule allows (may include types not in the pool). */
  account_types: string[];
  rule_source: "default" | "admin" | "pending";
  /** Allowed types that have the model and an active account. */
  served_by: string[];
  result: ModelResult;
  warnings: ModelAccessWarning[];
};

export type CatalogAccountType = {
  type: string;
  label: string;
  accounts: number;
  models: string[];
  fetched_at: string | null;
  failed: boolean;
};

export type FeatureModels = {
  search_model: string;
  real_chat_model: string;
  daily_chat_model: string;
};

export type ModelCatalog = {
  refreshed_at: string | null;
  cache_ttl_seconds: number;
  default_policy: "free_exposed" | "all_exposed" | "all_hidden";
  account_types: CatalogAccountType[];
  anonymous: { models: string[]; fetched_at: string | null; failed: boolean };
  models: CatalogModel[];
  summary: Record<ModelResult, number>;
  warnings: ModelAccessWarning[];
  features: FeatureModels;
  feature_defaults: FeatureModels;
  feature_options: string[];
  key_model_options: string[];
  image_models?: string[];
};

export type ModelRuleChange = { exposed?: boolean; account_types?: string[] };

export async function fetchModelCatalog() {
  return httpRequest<ModelCatalog>("/api/models/catalog");
}

export async function refreshModelCatalog() {
  return httpRequest<ModelCatalog>("/api/models/refresh", { method: "POST" });
}

export async function saveModelRules(body: {
  models?: Record<string, ModelRuleChange>;
  features?: Partial<FeatureModels>;
  default_policy?: ModelCatalog["default_policy"];
}) {
  return httpRequest<ModelCatalog>("/api/models/rules", { method: "PUT", body });
}