// Faces nobody has named are stored as "Unknown person 123456" (the number only
// keeps the tags apart), so show them as unnamed. Display only: ids and stored
// names are untouched.
export function tagDisplayName(name: string): string {
  return /^Unknown person \d+$/.test(name) ? 'Unnamed person' : name
}
