import { double } from "./double";

/**
 * Quadruples a number by doubling it twice.
 *
 * @param value - The number to quadruple.
 * @returns Four times the value.
 */
export const quadruple = (value: number): number => double(double(value));
