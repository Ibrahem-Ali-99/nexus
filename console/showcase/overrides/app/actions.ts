"use client";

// Static showcase: there is no sign-in and no session to start or end.
export type SignInState = { error: string | null };
export async function signIn(): Promise<SignInState> {
  return { error: "The static showcase has no sign-in." };
}
export async function startDemo(): Promise<SignInState> {
  return { error: "The static showcase has no sign-in." };
}
export async function signOut(): Promise<void> {}
