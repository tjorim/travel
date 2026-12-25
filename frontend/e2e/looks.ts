import type { Locale } from "./messages";

type Theme = "light" | "dark";

const themes: readonly Theme[] = ["light", "dark"];

/** Both languages and both themes, once each: for checks where the two do not affect each other. */
export const LOOKS: readonly (readonly [Locale, Theme])[] = [
  ["nl", "light"],
  ["en", "dark"],
];

/**
 * Every pair of language, theme and size, in half the runs of the full product: each size is seen in
 * both languages and both themes, and the language and theme swap partners from one size to the next.
 */
export function looks<Size>(sizes: readonly Size[]): [Locale, Theme, Size][] {
  return sizes.flatMap((size, index): [Locale, Theme, Size][] => [
    ["nl", themes[index % 2]!, size],
    ["en", themes[(index + 1) % 2]!, size],
  ]);
}
