import type { ReactNode } from "react";

// A form's inline error and its tie to the fields it is about (WEBUI_SPEC.md
// 7.4). The alert role announces the error when it appears; the tie lets a user
// who goes back to the field hear it again.

/** An error of a form, and the fields it is about: none for one such as an
 *  outage, which no field can mend. */
export interface FormError<Field extends string> {
  message: string;
  fields: readonly Field[];
}

export function FieldError({
  id,
  as: Tag = "span",
  className = "field-error",
  announce = true,
  children,
}: {
  id: string;
  as?: "span" | "p" | "div";
  className?: string;
  /** False for one that shows while the user is still filling the form in, with
   *  no mistake made yet. Its fields are described by it, but not invalid. */
  announce?: boolean;
  children: ReactNode;
}) {
  return (
    <Tag id={id} className={className} role={announce ? "alert" : undefined}>
      {children}
    </Tag>
  );
}

/** The attributes of a field, given the id of each error shown that is about it. */
export function fieldErrorProps(...errorIds: (string | false | undefined)[]): {
  "aria-invalid"?: true;
  "aria-describedby"?: string;
} {
  const shown = errorIds.filter((id) => typeof id === "string");
  return shown.length === 0
    ? {}
    : { "aria-invalid": true, "aria-describedby": shown.join(" ") };
}
