// Filter configuration (not content). Age ranges are generated from AGE_EDGES; nothing below 18 is ever allowed.
export const TAG_GROUPS = {
  appearance: ["redhead", "blonde", "brunette", "curvy", "slim"],
  category: ["young-adult", "mature", "milf"], // "young-adult" always means 18+
  personality: ["confident", "playful", "elegant", "shy", "romantic"],
} as const;
export type TagGroup = keyof typeof TAG_GROUPS;
export type TagId = (typeof TAG_GROUPS)[TagGroup][number];

// [18, 22, 26, 31, 36, 46] => 18-21, 22-25, 26-30, 31-35, 36-45, 46+
export const AGE_EDGES = [18, 22, 26, 31, 36, 46];
export type AgeBand = { key: string; min: number; max: number | null; label: string };
export function ageBands(): AgeBand[] {
  const edges = AGE_EDGES.map((e) => Math.max(18, e));
  return edges.map((min, i) => {
    const max = edges[i + 1] ? edges[i + 1] - 1 : null;
    return { key: max ? `${min}-${max}` : `${min}+`, min, max, label: max ? `${min}\u2013${max}` : `${min}+` };
  });
}
