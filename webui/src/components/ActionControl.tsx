import {
  type ComponentProps,
  type FocusEvent,
  type SyntheticEvent,
  useState,
} from "react";

// Controls that keep keyboard focus when they become disabled, as while the
// request they sent runs (WEBUI_SPEC.md 7.4). The browser takes the focus off a
// natively disabled control and does not give it back. So one that holds the
// focus is `aria-disabled` and ignores its use instead, and becomes natively
// disabled once the focus leaves it.

type FocusProps<E extends Element> = {
  disabled?: boolean;
  onFocus?: (event: FocusEvent<E>) => void;
  onBlur?: (event: FocusEvent<E>) => void;
};

function useKeepFocus<E extends Element>({
  disabled = false,
  onFocus,
  onBlur,
}: FocusProps<E>) {
  const [focused, setFocused] = useState(false);
  const inert = disabled && focused;
  return {
    inert,
    props: {
      disabled: disabled && !focused,
      "aria-disabled": inert || undefined,
      onFocus: (event: FocusEvent<E>) => {
        setFocused(true);
        onFocus?.(event);
      },
      onBlur: (event: FocusEvent<E>) => {
        // Not lost for good to a window that loses focus, which leaves the
        // control the active element, or to a dialog opened from the control,
        // which hands it back on closing: a confirm closes just as its request
        // disables the control. A dialog the control is in hands nothing back.
        const dialog = event.relatedTarget?.closest('[role="dialog"]');
        setFocused(
          document.activeElement === event.currentTarget ||
            dialog?.contains(event.currentTarget) === false,
        );
        onBlur?.(event);
      },
    },
  };
}

function ignore(event: SyntheticEvent) {
  event.preventDefault();
  event.stopPropagation();
}

export function ActionButton(props: ComponentProps<"button">) {
  const { inert, props: focusProps } = useKeepFocus(props);
  return (
    <button
      type="button"
      {...props}
      {...focusProps}
      // The capture phase, so neither `onClick` nor a form's submit runs.
      onClickCapture={inert ? ignore : undefined}
      onKeyDown={inert ? undefined : props.onKeyDown}
    />
  );
}

export function ActionCheckbox(props: Omit<ComponentProps<"input">, "type">) {
  const { inert, props: focusProps } = useKeepFocus(props);
  return (
    <input
      {...props}
      {...focusProps}
      type="checkbox"
      onClickCapture={inert ? ignore : undefined}
    />
  );
}

export function ActionSelect(props: ComponentProps<"select">) {
  const { inert, props: focusProps } = useKeepFocus(props);
  return (
    <select
      {...props}
      {...focusProps}
      onMouseDownCapture={inert ? ignore : undefined}
      onKeyDownCapture={
        inert
          ? (event) => {
              // Tab leaves, Escape is a dialog's, and Ctrl or Meta the browser's.
              if (
                event.key !== "Tab" &&
                event.key !== "Escape" &&
                !event.ctrlKey &&
                !event.metaKey
              ) {
                event.preventDefault();
              }
            }
          : undefined
      }
    />
  );
}
