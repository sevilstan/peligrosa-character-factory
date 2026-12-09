import type { Localized } from "@/lib/locales";

/** Shape of one character in the catalog (src/data/characters.ts). */
export type CharacterBase = {
  id: string; // used in the Telegram deep link: start=char_<id>
  slug: string; // used in /characters/<slug>
  name: string;
  description: Localized<string>;
  personality: Localized<string>;
  age?: number; // 18 or older. Leave unset if unknown (ages under 18 are ignored)
  tags: string[]; // known ids (see TAG_GROUPS) get translated labels and filters; any other ascii id still works as a clickable tag
  openingMessage?: Localized<string>; // currently not shown on the site
  role?: Localized<string>; // optional roleplay role, e.g. shown on cards
  isActive: boolean;
  isNew?: boolean; // shows a "New" badge on cards and the profile
};

export type Block = { t: "h2" | "p"; text: string } | { t: "ul"; items: string[] };

/** Shape of one blog post. Static posts use `body` (blocks); posts from the backend use `markdown`. */
export type Post = {
  slug: string;
  date: string;
  title: Localized<string>;
  description: Localized<string>;
  body?: Localized<Block[]>;
  markdown?: Localized<string>;
  cover?: string;
};
