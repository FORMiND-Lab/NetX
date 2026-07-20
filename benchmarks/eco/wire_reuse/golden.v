module top(a, b, c, d, f);
  input a, b, c, d;
  output f;
  xor g1(f, c, d);
endmodule
