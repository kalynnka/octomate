export interface GlossaryEntry {
  id: string;
  term: string;
  aliases: string[];
  caseSensitive?: boolean;
  category: { en: string; zh: string };
  summary: { en: string; zh: string };
  href: { en: string; zh: string };
}

export declare const GLOSSARY: GlossaryEntry[];
export declare const GLOSSARY_BY_ID: Record<string, GlossaryEntry>;
