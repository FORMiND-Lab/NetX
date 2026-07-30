// Functional models for the technology-neutral primitive.lib cells.
// These models are used only when the mapped netlist is read back for formal
// verification and BTOR2 export.

module BUF(input A, output Y);
  buf (Y, A);
endmodule

module NOT(input A, output Y);
  not (Y, A);
endmodule

module AND2(input A, B, output Y);
  and (Y, A, B);
endmodule

module OR2(input A, B, output Y);
  or (Y, A, B);
endmodule

module NAND2(input A, B, output Y);
  nand (Y, A, B);
endmodule

module NOR2(input A, B, output Y);
  nor (Y, A, B);
endmodule

module XOR2(input A, B, output Y);
  xor (Y, A, B);
endmodule

module XNOR2(input A, B, output Y);
  xnor (Y, A, B);
endmodule

module DFF_N(input D, C, output reg Q);
  always @(negedge C) Q <= D;
endmodule

module DFF_P(input D, C, output reg Q);
  always @(posedge C) Q <= D;
endmodule

module DFF_NN0(input D, R, C, output reg Q);
  always @(negedge C or negedge R)
    if (!R) Q <= 1'b0; else Q <= D;
endmodule

module DFF_NN1(input D, R, C, output reg Q);
  always @(negedge C or negedge R)
    if (!R) Q <= 1'b1; else Q <= D;
endmodule

module DFF_NP0(input D, R, C, output reg Q);
  always @(negedge C or posedge R)
    if (R) Q <= 1'b0; else Q <= D;
endmodule

module DFF_NP1(input D, R, C, output reg Q);
  always @(negedge C or posedge R)
    if (R) Q <= 1'b1; else Q <= D;
endmodule

module DFF_PN0(input D, R, C, output reg Q);
  always @(posedge C or negedge R)
    if (!R) Q <= 1'b0; else Q <= D;
endmodule

module DFF_PN1(input D, R, C, output reg Q);
  always @(posedge C or negedge R)
    if (!R) Q <= 1'b1; else Q <= D;
endmodule

module DFF_PP0(input D, R, C, output reg Q);
  always @(posedge C or posedge R)
    if (R) Q <= 1'b0; else Q <= D;
endmodule

module DFF_PP1(input D, R, C, output reg Q);
  always @(posedge C or posedge R)
    if (R) Q <= 1'b1; else Q <= D;
endmodule
