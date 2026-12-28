export function clean(user, log) {
  /*
  if (!user.admin) {
    throw new Error('admins only');
  }
  */
  return log;
}

export function limit(count) {
  return count + 2;
}
