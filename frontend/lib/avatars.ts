/**
 * Avatar pool — 10 static images under /public/avatars.
 *
 * The account's face is `user_profiles.avatar_id`, chosen once on the first
 * authenticated request and never replaced. `avatarUrlForUser` is only the
 * paint used before that row answers; its hash must match
 * `storage.user_profile_store.avatar_id_for_user`.
 */

export const AVATAR_COUNT = 10;

/** djb2 string hash — stable across sessions and renders. */
function hashSeed(seed: string): number {
  let h = 5381;
  for (let i = 0; i < seed.length; i++) {
    h = ((h << 5) + h + seed.charCodeAt(i)) | 0;
  }
  return Math.abs(h);
}

/** Stable pseudo-random index into the avatar pool for one user. */
export function avatarIndexForUser(seed: string | null | undefined): number {
  const key = String(seed || "").trim() || "anon";
  return hashSeed(key) % AVATAR_COUNT;
}

/** Public URL for a stored pool id (1..10). */
export function avatarUrlForId(avatarId: number | null | undefined): string | null {
  if (!Number.isInteger(avatarId) || avatarId == null) return null;
  if (avatarId < 1 || avatarId > AVATAR_COUNT) return null;
  return `/avatars/avatar-${avatarId}.svg`;
}

/** Public URL of this user's avatar from the pool, before the profile row loads. */
export function avatarUrlForUser(seed: string | null | undefined): string {
  return `/avatars/avatar-${avatarIndexForUser(seed) + 1}.svg`;
}
