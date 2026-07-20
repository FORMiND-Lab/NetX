module top(a, b, c, d, f);
  input a, b, c, d;
  output f;
  and g1(f, a, b);
  xor g2(w, c, d);
endmodule
