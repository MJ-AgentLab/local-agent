const shapes = {
  add: "M12 5v14M5 12h14",
  talk: "M5 4h14q2 0 2 2v10q0 2-2 2H9l-6 3V6q0-2 2-2ZM8 9h8M8 13h5",
  book: "M6 3h13v18H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM4 19a2 2 0 0 1 2-2h13M9 8h6M9 12h4",
  trash: "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7",
  close: "M6 6l12 12M18 6 6 18",
  refresh: "M20 6v5h-5M4 18v-5h5M20 11a8 8 0 0 0-15-3M4 13a8 8 0 0 0 15 3",
  send: "M12 20V4M5 11l7-7 7 7",
  stop: "M6 6h12v12H6Z",
  panel: "M3 4h18v16H3ZM9 4v16",
  arrow: "M5 12h14M13 6l6 6-6 6",
};
export function Icon({ name }: { name: keyof typeof shapes }) {
  return <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={shapes[name]} /></svg>;
}

export function Mark() {
  return <svg className="mark" viewBox="0 0 52 52" fill="none" aria-hidden="true">
    <path d="M26 2 48 15 26 28 4 15Z" fill="#287960" />
    <path d="m4 24 22 13 22-13M4 33l22 13 22-13" stroke="#41a67f" strokeWidth="4.5" strokeLinejoin="round" />
    <path d="M26 9 36 15 26 21 16 15Z" fill="#d8f5d8" />
  </svg>;
}
