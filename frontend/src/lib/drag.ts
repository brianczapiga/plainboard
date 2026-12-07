// A drag that starts in the page (an attachment's picture, a link) can carry the dragged image as a file. Only
// files dragged in from outside the page are uploads, else dropping an attachment back would upload it again.
let inside = false;
if (typeof document !== "undefined") {
  document.addEventListener("dragstart", () => (inside = true), true);
  document.addEventListener("dragend", () => (inside = false), true);
  // dragend misses a source removed during the drag; drop handlers below the document have run by now.
  document.addEventListener("drop", () => setTimeout(() => (inside = false)));
}

type Drag = { dataTransfer: DataTransfer | null };

export const dragsFiles = (e: Drag) => !inside && !!e.dataTransfer?.types.includes("Files");

export const droppedFiles = (e: Drag): File[] => (dragsFiles(e) ? Array.from(e.dataTransfer!.files) : []);
